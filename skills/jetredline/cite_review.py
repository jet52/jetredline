#!/usr/bin/env python3
"""
Citation Review Generator — produces an HTML review page (plus, when
record/brief/local PDFs are embedded, a sibling <stem>_pdfs/ sidecar
directory that must travel with it; --bundle zips both, --link-pdfs
embeds nothing) for human review of citations in a judicial opinion or
bench memo.

Left sidebar lists all citations with status indicators.
Main pane is split horizontally: full draft opinion on top (with paragraph
anchors and scrolling), cited authority on bottom (iframe for ND sources,
"open in new tab" for others).  Keyboard navigation: j/k to move between
citations, v/f/s to mark verified/flagged/skipped, n to focus notes field.

Usage:
    python3 cite_review.py --opinion opinion.md --sources-dir <TMPDIR>/sources \\
        --output cite-review.html --title "2026 ND 42, State v. Henderson"

    # Or pipe cite_check.py JSON directly:
    python3 cite_review.py --opinion opinion.md --cite-json cites.json \\
        --output cite-review.html
"""

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

# Sibling module. Direct script invocation puts this file's directory on
# sys.path, but importing cite_review from elsewhere does not — make it work
# either way, as the lib/ imports below already do.
if str(Path(__file__).parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).parent))
import media_sources as _media
import parallel_check as _pcheck
import review_state as _rstate
import usreports_pdf as _usr
import govinfo_pdf as _gov

# ---------------------------------------------------------------------------
# Paragraph splitting
# ---------------------------------------------------------------------------

_PARA_RE = re.compile(
    r"(?:^|\n)"           # start of text or newline
    r"\s*"
    r"\[?¶\s*(\d+)\]?"    # ¶ marker with optional brackets, capture number
)

# Fallback: numbered paragraph markers like "1.  " (markdown ordered-list style)
_PARA_NUM_RE = re.compile(
    r"(?:^|\n)"           # start of text or newline
    r"\s*"
    r"(\d+)\.\s+"          # number, dot, whitespace
)


def _split_paragraphs(text: str) -> list[dict]:
    """Split opinion text into paragraphs keyed by ¶ number.

    Returns list of {"num": int|None, "text": str, "start": int, "end": int},
    where start/end span the paragraph (marker included) in ``text`` so
    character positions can be mapped to paragraphs.
    Supports both [¶ N] markers and numbered-list style (N.  text).
    """
    para_matches = list(_PARA_RE.finditer(text))
    num_matches = list(_PARA_NUM_RE.finditer(text))

    # Prefer numbered-list markers when they yield more paragraphs,
    # since ¶ may also appear in citation pinpoints (e.g., "2020 ND 30, ¶ 6")
    if num_matches and len(num_matches) > len(para_matches):
        matches = num_matches
    elif para_matches:
        matches = para_matches
    else:
        # No markers at all — treat entire text as one block
        return [{"num": None, "text": text.strip(), "start": 0, "end": len(text)}]

    paragraphs = []
    for i, m in enumerate(matches):
        num = int(m.group(1))
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        paragraphs.append({"num": num, "text": text[start:end].strip(),
                           "start": m.start(), "end": end})
    return paragraphs


def _preprocess_like_scanner(text: str) -> str:
    """Apply jetcite's document preprocessing, or identity if unavailable.

    Citation positions in cite_check JSON index into
    preprocess_document_text(text); paragraph spans must be computed on the
    same text or position→paragraph mapping drifts.
    """
    try:
        from jetcite.cleanup import preprocess_document_text
    except ImportError:
        lib = Path(__file__).parent / "lib"
        if str(lib) not in sys.path:
            sys.path.insert(0, str(lib))
        try:
            from jetcite.cleanup import preprocess_document_text
        except ImportError:
            return text
    return preprocess_document_text(text)


def _locate_occurrence(pp_paragraphs: list[dict], pp_text: str,
                       position: int, cite_text: str) -> tuple[int | None, int]:
    """Map a citation's character position to (paragraph num, occurrence index).

    The occurrence index counts earlier appearances of cite_text within the
    same paragraph, so the UI can highlight the exact instance even when the
    identical string ("Id.", a repeated short cite) appears more than once.
    """
    for p in pp_paragraphs:
        if p["start"] <= position < p["end"]:
            segment = pp_text[p["start"]:position]
            return p["num"], segment.count(cite_text) if cite_text else 0
    return None, 0


def _find_paragraph(paragraphs: list[dict], cite_text: str) -> dict | None:
    """Find the paragraph containing a citation string."""
    for p in paragraphs:
        if cite_text in p["text"]:
            return p
    # Fallback: try normalized whitespace matching
    normalized = " ".join(cite_text.split())
    for p in paragraphs:
        if normalized in " ".join(p["text"].split()):
            return p
    return None


# ---------------------------------------------------------------------------
# Opinion to HTML
# ---------------------------------------------------------------------------

# Convert markdown links [text](url) to HTML after escaping.
# Matches the escaped form: [text](url) where brackets/parens are literal
# (not escaped by html.escape).
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")


def _escape_with_links(text: str) -> str:
    """HTML-escape text but render markdown links as clickable <a> tags."""
    # First convert links to placeholders, then escape the rest
    parts = []
    last = 0
    for m in _MD_LINK_RE.finditer(text):
        # Escape text before this link
        parts.append(html.escape(text[last:m.start()]))
        # Render link as HTML
        label = html.escape(m.group(1))
        url = html.escape(m.group(2))
        parts.append(
            f'<a class="draft-link" href="{url}" target="_blank" title="{url}">{label}</a>'
        )
        last = m.end()
    parts.append(html.escape(text[last:]))
    return "".join(parts)


def _format_spans_from_docx(
        docx_path, opinion_text: str,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Recover formatting spans from the original .docx.

    The extracted opinion markdown is plain text; italics (case names, Id.,
    signals, added emphasis) and block-quote indentation live only in the
    .docx. Walk the document's paragraphs, locate each paragraph's text
    inside ``opinion_text``, and return two absolute (start, end) span
    lists: (italic_spans, quote_spans). Quote paragraphs are detected by a
    quote-ish paragraph style (BlockQuote, Quote, IntenseQuote, BlockText)
    or a direct left indent ≥ 430 twips. Purely presentational — the
    citation scanner and position mapping never see these spans. Failures
    degrade to plain rendering, never an error.
    """
    import zipfile
    from defusedxml.minidom import parseString
    try:
        with zipfile.ZipFile(docx_path) as z:
            dom = parseString(z.read("word/document.xml").decode("utf-8"))
    except Exception as e:  # zip/XML/read errors — render without formatting
        print(f"Warning: could not read --docx for formatting ({e}); "
              "rendering plain.", file=sys.stderr)
        return [], []
    body = dom.getElementsByTagName("w:body")
    if not body:
        return [], []
    spans: list[list[int]] = []
    quote_spans: list[tuple[int, int]] = []
    cursor = 0
    for p in body[0].getElementsByTagName("w:p"):
        style_val, indent_left = "", 0
        ppr = next((c for c in p.childNodes if c.nodeName == "w:pPr"), None)
        if ppr is not None:
            ps = ppr.getElementsByTagName("w:pStyle")
            if ps:
                style_val = ps[0].getAttribute("w:val") or ""
            ind = ppr.getElementsByTagName("w:ind")
            if ind:
                for attr in ("w:left", "w:start"):
                    v = ind[0].getAttribute(attr)
                    if v:
                        try:
                            indent_left = max(indent_left, int(v))
                        except ValueError:
                            pass
        sv = style_val.lower()
        is_quote = ("quote" in sv or "blocktext" in sv or indent_left >= 430)
        parts: list[str] = []
        italic_runs: list[tuple[int, int]] = []
        pos = 0
        for r in p.getElementsByTagName("w:r"):
            anc, deleted = r.parentNode, False
            while anc is not None and anc is not p:
                if anc.nodeName == "w:del":
                    deleted = True
                    break
                anc = anc.parentNode
            if deleted:
                continue
            rtext = ""
            for child in r.childNodes:
                if child.nodeName == "w:t":
                    rtext += child.firstChild.nodeValue if child.firstChild else ""
                elif child.nodeName == "w:tab":
                    rtext += "\t"
            if not rtext:
                continue
            italic = False
            rpr = [c for c in r.childNodes if c.nodeName == "w:rPr"]
            if rpr:
                for i_el in rpr[0].getElementsByTagName("w:i"):
                    italic = i_el.getAttribute("w:val") not in ("0", "false", "none")
                    break
            if italic:
                italic_runs.append((pos, pos + len(rtext)))
            parts.append(rtext)
            pos += len(rtext)
        para_text = "".join(parts)
        stripped = para_text.strip()
        if not stripped:
            continue
        idx = opinion_text.find(stripped, cursor)
        if idx < 0:
            idx = opinion_text.find(stripped)
        if idx < 0:
            continue
        if is_quote:
            quote_spans.append((idx, idx + len(stripped)))
        if italic_runs:
            base = idx - (len(para_text) - len(para_text.lstrip()))
            for s, e in italic_runs:
                a = max(base + s, idx)
                b = min(base + e, idx + len(stripped))
                if b <= a:
                    continue
                if spans and spans[-1][1] == a:
                    spans[-1][1] = b
                else:
                    spans.append([a, b])
        cursor = idx + len(stripped)
    return [(s, e) for s, e in spans], quote_spans


def _render_with_italics(segment: str, abs_start: int,
                         italic_spans: list[tuple[int, int]] | None) -> str:
    """Escape a text segment, wrapping the italic spans it overlaps in <em>.

    ``abs_start`` is the segment's offset in the full opinion text, the
    coordinate system of ``italic_spans``.
    """
    if not italic_spans:
        return _escape_with_links(segment)
    end_abs = abs_start + len(segment)
    rel = sorted((max(s, abs_start) - abs_start, min(e, end_abs) - abs_start)
                 for s, e in italic_spans if s < end_abs and e > abs_start)
    if not rel:
        return _escape_with_links(segment)
    parts: list[str] = []
    cur = 0
    for s, e in rel:
        s = max(s, cur)
        if e <= s:
            continue
        parts.append(_escape_with_links(segment[cur:s]))
        parts.append("<em>" + _escape_with_links(segment[s:e]) + "</em>")
        cur = e
    parts.append(_escape_with_links(segment[cur:]))
    return "".join(parts)


# A block-quote line as extract_text.py marks it: "> " before the text.
# Group 1 is the quoted text, without the marker.
_MD_QUOTE_LINE_RE = re.compile(r"(?m)^[ \t]*>[ \t]?([^\n]*)$")
# The marker left dangling at the end of the text that precedes a quote span.
_MD_QUOTE_MARKER_TAIL_RE = re.compile(r"(?:^|(?<=\n))[ \t]*>[ \t]*$")


def _render_body(body: str, body_start: int,
                 italic_spans: list[tuple[int, int]] | None,
                 quote_spans: list[tuple[int, int]] | None) -> str:
    """Render a paragraph body, wrapping quote spans in <blockquote>.

    Block-quote paragraphs sit between two ¶ markers, so _split_paragraphs
    absorbs them into the preceding paragraph's body; without the spans they
    render as one flowing paragraph. Everything stays inside the caller's
    .opinion-para div so anchors and highlighting are unaffected.

    Quote spans come from two places: ``quote_spans`` (recovered from the
    .docx, when --docx was given) and the "> " markers extract_text.py puts
    in the markdown itself. The markers are dropped from the rendered text.
    """
    end_abs = body_start + len(body)
    marked = [(body_start + m.start(1), body_start + m.end(1))
              for m in _MD_QUOTE_LINE_RE.finditer(body) if m.group(1).strip()]
    q = sorted(set(
        [(max(s, body_start), min(e, end_abs))
         for s, e in (quote_spans or []) if s < end_abs and e > body_start]
        + marked))
    if not q:
        return _render_with_italics(body, body_start, italic_spans)
    parts: list[str] = []
    cur = body_start
    for s, e in q:
        s = max(s, cur)
        if e <= s:
            continue
        seg = _MD_QUOTE_MARKER_TAIL_RE.sub(
            "", body[cur - body_start:s - body_start])
        if seg.strip():
            parts.append(_render_with_italics(seg, cur, italic_spans))
        parts.append(
            '<blockquote class="opinion-quote">'
            + _render_with_italics(body[s - body_start:e - body_start],
                                   s, italic_spans)
            + '</blockquote>')
        cur = e
    tail = body[cur - body_start:]
    if tail.strip():
        parts.append(_render_with_italics(tail, cur, italic_spans))
    return "".join(parts)


# A section heading ("I", "A", "1", "a", "(a)") sits between two ¶ markers,
# so _split_paragraphs absorbs it into the tail of the preceding paragraph.
# Detected at render time and emitted as its own heading div instead. A
# Roman numeral may follow a single newline (the original rule); every other
# token must stand alone after a blank line, so prose ending in "Plan A" or
# a transcript's "A. Yes." line is never taken for a heading.
_ROMAN_HEADING_RE = re.compile(r"\n\s*([IVXLCDM]{1,7}\.?)\s*$")
# A heading marked by extract_text.py from the paragraph's Word style
# ("# I", "## A", "### 1"). When the text carries any such marker the
# headings are read from the markers alone and the text-shape patterns
# around this one are not consulted: they exist for drafts with no style
# information (PDF or plain-text input).
_MD_HEADING_TAIL_RE = re.compile(r"\n[ \t]*(#{1,6})[ \t]+(\S[^\n]*?)[ \t]*$")
_MD_HEADING_LINE_RE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")
_SUB_HEADING_RE = re.compile(
    r"\n[ \t]*\n[ \t]*((?:[A-Z]|\d{1,2}|[a-z]|\([a-z0-9]{1,3}\))\.?)[ \t]*$")


def _heading_level(token: str) -> int:
    """1 = Roman numeral, 2 = capital letter, 3 = digit / lowercase / (x).

    Single letters I, V and X are read as Roman; C, D, L and M as the
    second-level letters they almost always are in an opinion outline.
    """
    t = token.rstrip(".")
    if re.fullmatch(r"[IVXLCDM]{2,7}", t) or t in ("I", "V", "X"):
        return 1
    if re.fullmatch(r"[A-Z]", t):
        return 2
    return 3


def _opinion_to_html(text: str, paragraphs: list[dict],
                     italic_spans: list[tuple[int, int]] | None = None,
                     quote_spans: list[tuple[int, int]] | None = None) -> str:
    """Convert opinion text to HTML fragment with paragraph anchors."""
    if not paragraphs or paragraphs[0]["num"] is None:
        return (f'<div class="opinion-text">'
                f'{_render_body(text, 0, italic_spans, quote_spans)}</div>')

    parts = []
    # Header text before the first paragraph marker.  _split_paragraphs
    # already chose the marker style and recorded the first marker's start.
    first_start = paragraphs[0]["start"]
    if first_start > 0:
        header = text[:first_start].strip()
        if header:
            hdr_start = text.find(header)
            parts.append(
                f'<div class="opinion-header">'
                f'{_render_with_italics(header, hdr_start, italic_spans)}</div>'
            )

    marked_headings = bool(_MD_HEADING_LINE_RE.search(text))
    for p in paragraphs:
        pid = f'para-{p["num"]}' if p["num"] is not None else "para-0"
        body = p["text"]
        headings = []   # (title, level)
        while True:
            if marked_headings:
                m = _MD_HEADING_TAIL_RE.search(body)
                if not m:
                    break
                headings.insert(0, (m.group(2), min(len(m.group(1)), 3)))
            else:
                m = (_ROMAN_HEADING_RE.search(body)
                     or _SUB_HEADING_RE.search(body))
                if not m:
                    break
                headings.insert(0, (m.group(1), _heading_level(m.group(1))))
            body = body[:m.start()].rstrip()
        # Absolute offset of the (stripped) body within ``text`` — the
        # coordinate system the formatting spans are expressed in.
        body_start = text.find(body, p["start"]) if body else p["start"]
        escaped = _render_body(body, body_start, italic_spans, quote_spans)
        parts.append(
            f'<div class="opinion-para" id="{pid}">'
            f'<span class="para-marker">[¶{p["num"]}]</span> '
            f'{escaped}</div>'
        )
        for h, level in headings:
            parts.append(f'<div class="opinion-heading level-{level}">'
                         f'{html.escape(h)}</div>')
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Citation data
# ---------------------------------------------------------------------------

def _disable_url_resolution():
    """Monkey-patch jetcite to skip all HTTP URL resolution."""
    saved = {}
    import jetcite.scanner as _scanner
    saved["scanner"] = _scanner.resolve_nd_opinion_urls
    _scanner.resolve_nd_opinion_urls = lambda cites: None
    from jetcite.sources import ndcourts as _ndcourts
    saved["ndcourts"] = _ndcourts.resolve_nd_opinion_url
    _ndcourts.resolve_nd_opinion_url = lambda year, number: None
    from jetcite.patterns import neutral as _neutral
    if hasattr(_neutral, "resolve_nd_opinion_url"):
        saved["neutral"] = _neutral.resolve_nd_opinion_url
        _neutral.resolve_nd_opinion_url = lambda year, number: None
    return saved


def _restore_url_resolution(saved: dict):
    """Undo _disable_url_resolution."""
    import jetcite.scanner as _scanner
    _scanner.resolve_nd_opinion_urls = saved["scanner"]
    from jetcite.sources import ndcourts as _ndcourts
    _ndcourts.resolve_nd_opinion_url = saved["ndcourts"]
    if "neutral" in saved:
        from jetcite.patterns import neutral as _neutral
        _neutral.resolve_nd_opinion_url = saved["neutral"]


def _load_citations(opinion_path: Path, cite_json_path: Path | None,
                    sources_dir: str | None, local_only: bool = False) -> list[dict]:
    """Load citation JSON — from file or by running cite_check.

    ``sources_dir`` is this run's sources directory (see cite_check): the
    text ndlaw_export.py wrote there is embedded, and case text still missing
    is fetched into it. --local-only skips all HTTP calls and embeds only
    what the directory already holds.
    """
    if cite_json_path and cite_json_path.exists():
        return json.loads(cite_json_path.read_text(encoding="utf-8"))

    # Import and run cite_check directly.
    # Always disable per-citation URL resolution during scanning — it's
    # slow and we derive direct URLs from local paths instead.  Only the
    # explicit fetch step below needs web access.
    skill_dir = Path(__file__).parent
    sys.path.insert(0, str(skill_dir))
    # The vendored jetcite must be importable before _disable_url_resolution
    # touches jetcite modules (cite_check's own bootstrap runs too late).
    lib_dir = skill_dir / "lib"
    if str(lib_dir) not in sys.path:
        sys.path.insert(1, str(lib_dir))
    try:
        saved = _disable_url_resolution()

        from cite_check import fetch_source, scan_opinion
        text = opinion_path.read_text(encoding="utf-8")
        result = scan_opinion(text, sources_dir=sources_dir)

        _restore_url_resolution(saved)

        # Fetch missing case text (unless local_only)
        if not local_only and sources_dir:
            _FETCHABLE = {
                "neutral_cite", "us_supreme_court",
                "federal_reporter", "regional_reporter",
            }
            to_fetch = [
                e for e in result
                if not e.get("local_exists") and e.get("url")
                and e.get("cite_type") in _FETCHABLE
                and not e.get("is_repeat")
            ]
            if to_fetch:
                # Build Citation objects for the fetch by re-scanning with
                # resolution disabled.  Only needed when something is
                # actually missing.
                saved2 = _disable_url_resolution()
                from jetcite import scan_text as _st
                cite_objs = {c.normalized: c for c in _st(text)}
                _restore_url_resolution(saved2)

                total = len(to_fetch)
                print(f"  Fetching {total} citation(s) into {sources_dir} ...",
                      file=sys.stderr)
                for i, entry in enumerate(to_fetch, 1):
                    cite = cite_objs.get(entry["normalized"])
                    if cite is None:
                        continue
                    norm = entry["normalized"]
                    print(f"  [{i}/{total}] {norm} ...",
                          file=sys.stderr, end="", flush=True)
                    try:
                        if fetch_source(cite, sources_dir) is not None:
                            entry["local_exists"] = True
                            print(" fetched", file=sys.stderr)
                        else:
                            print(" not available", file=sys.stderr)
                    except Exception as exc:
                        print(f" error: {exc}", file=sys.stderr)

            # Short forms read their parent's text: refresh what they inherit.
            from cite_check import annotate_short_forms
            annotate_short_forms(result)

        return result
    finally:
        sys.path.pop(0)


# Pattern to extract neutral citation from opinion local paths
# e.g., <sources>/2008ND228.md → 2008ND228
_ND_LOCAL_PATH_RE = re.compile(r"/(\d{4}ND\d+)\.md$")


# Domains whose pages can be loaded in an iframe (no X-Frame-Options block).
# Used only when no embedded text is available for the citation.
_IFRAME_OK_DOMAINS = frozenset({
    "ndlegis.gov",          # N.D.C.C. chapter PDFs (#nameddest jumps to §),
                            # N.D.A.C. article PDFs
    "www.ndcourts.gov",     # opinion PDFs; court rules as HTML
    "ndcourts.gov",
    "ndconst.org",          # ND Constitution, article/section HTML
    "www.ndconst.org",
})

# Web-source provenance, keyed by host (leading "www." stripped). "official"
# is reserved for the government entity that issued or publishes the cited
# text; everything else is an unofficial copy and the badge says so. Unknown
# hosts default to unofficial.
#   host → (pane label, badge text, badge class, tooltip)
_URL_SOURCE_INFO = {
    "ndcourts.gov": ("ndcourts.gov", "official", "is-official",
                     "The court's own published text."),
    "ndlegis.gov": ("ndlegis.gov", "official", "is-official",
                    "The Legislative Branch's published text."),
    "supremecourt.gov": ("supremecourt.gov", "official", "is-official",
                         "The Supreme Court's own publication."),
    "govinfo.gov": ("govinfo.gov", "official", "is-official",
                    "U.S. Government Publishing Office text."),
    "ecfr.gov": ("eCFR", "official", "is-official",
                 "The Office of the Federal Register's eCFR."),
    "azleg.gov": ("azleg.gov", "official", "is-official",
                  "The Arizona Legislature's published text."),
    "apps.azsos.gov": ("azsos.gov", "official", "is-official",
                       "The Arizona Secretary of State's published text."),
    "azcourts.gov": ("azcourts.gov", "official", "is-official",
                     "The Arizona courts' published text."),
    "legis.iowa.gov": ("legis.iowa.gov", "official", "is-official",
                       "The Iowa Legislature's published text."),
    "tile.loc.gov": ("U.S. Reports (LOC)", "official scan", "is-official",
                     "Scan of the official U.S. Reports print, hosted by "
                     "the Library of Congress."),
    "constitution.congress.gov": ("congress.gov", "official", "is-official",
                                  "Constitution Annotated — the official "
                                  "U.S. Constitution text published by the "
                                  "Library of Congress for Congress."),
    "ndconst.org": ("ndconst.org", "unofficial", "",
                    "Compiled copy, not an official source. Verify against "
                    "the official text before relying on it."),
    "courtlistener.com": ("CourtListener", "unofficial", "",
                          "Free Law Project copy, not the official text."),
    "supreme.justia.com": ("Justia", "unofficial", "",
                           "Commercial republication, not the official text."),
    "law.cornell.edu": ("Cornell LII", "unofficial", "",
                        "Legal Information Institute copy, not the official "
                        "text."),
    "constitutioncenter.org": ("Constitution Center", "unofficial", "",
                               "National Constitution Center copy, not the "
                               "official text."),
}


def _url_source_info(url: str) -> tuple[str, str, str, str]:
    """(label, badge, badge_class, tooltip) for a web source URL's host."""
    host = (urlparse(url).netloc or "").lower()
    bare = host[4:] if host.startswith("www.") else host
    info = _URL_SOURCE_INFO.get(bare) or _URL_SOURCE_INFO.get(host)
    if info:
        return info
    return (bare or "Web source", "unofficial", "",
            "Unrecognized source — not verified as official.")


# PDF.js CDN version
_PDFJS_CDN_DEFAULT = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/4.10.38"
# Set once by main() from --pdfjs-cdn. A module-level value rather than a
# threaded parameter because the two viewer builders sit several layers
# down and nothing else in the run varies it.
_PDFJS_CDN_OVERRIDE: str | None = None


def _pdfjs_cdn(override: str | None = None) -> str:
    """Base URL for pdf.min.mjs / pdf.worker.min.mjs.

    Overridable because the embedded viewers are useless where cdnjs is
    blocked, which is common on court and agency networks: --pdfjs-cdn, else
    $JETREDLINE_PDFJS_CDN, else cdnjs. Vendoring the library instead is not
    an option -- an ES module imported from a file:// page is CORS-blocked --
    so the escape hatch has to be a different host, not a local copy.
    """
    import os
    return (override or _PDFJS_CDN_OVERRIDE
            or os.environ.get("JETREDLINE_PDFJS_CDN")
            or _PDFJS_CDN_DEFAULT).rstrip("/")

# Self-contained PDF.js viewer HTML template.
# The search term is read from the URL hash (#search=...) so one viewer file
# can serve multiple pinpoints for the same opinion.
# Placeholder: __PDF_BASE64__
_PDFJS_VIEWER_TEMPLATE_RAW = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>PDF Viewer</title>
<style>
html, body { margin:0; padding:0; background:#444; height:100%%; overflow:auto; }
#pages { display:flex; flex-direction:column; align-items:center; gap:4px; padding:4px; }
.pgwrap { position:relative; background:#fff; box-shadow:0 1px 4px rgba(0,0,0,.4); }
.pgwrap canvas { display:block; }
.pgnum { position:absolute; top:2px; left:4px; font:10px/1 system-ui,sans-serif;
  color:#999; z-index:2; }
.hl-box { position:absolute; background:rgba(253,230,138,.55);
  outline:2px solid #d4a017; border-radius:2px; z-index:1; pointer-events:none; }
.target-page { outline:3px solid #5b8def; outline-offset:2px; }
#loading { color:#ccc; font:14px/1.4 system-ui,sans-serif; text-align:center; padding:40px; }
#search-bar { position:fixed; top:0; right:0; background:rgba(0,0,0,.75);
  color:#eee; font:12px/1.4 system-ui,sans-serif; padding:6px 12px;
  border-radius:0 0 0 6px; z-index:10; }
</style>
</head>
<body>
<div id="search-bar"></div>
<div id="loading">Loading PDF\u2026</div>
<div id="pages"></div>
<script>
// A failed ES-module import raises no unhandledrejection and reaches no
// error handler -- the module body simply never runs -- so a blocked CDN
// leaves "Loading PDF..." on screen indefinitely with nothing to click and
// nothing in the console a reader would think to open. This timer is the
// only thing that notices, and it names the host so the fix is obvious.
setTimeout(function () {
  if (window.__pdfjsLoaded) return;
  var l = document.getElementById('loading');
  if (!l) return;
  l.innerHTML = 'Could not load the PDF viewer from <b>%(cdnhost)s</b> within '
    + '15 seconds \u2014 the host is most likely blocked on this network.<br><br>'
    + 'Rebuild the review page with a reachable mirror:<br>'
    + '<code>cite_review.py --pdfjs-cdn https://your-mirror/pdf.js/4.10.38 ...</code>'
    + '<br>or set <code>JETREDLINE_PDFJS_CDN</code>.<br><br>'
    + 'The cited source is still readable in its original PDF; only the '
    + 'embedded viewer needs the library.';
}, 15000);
</script>
<script type="module">
import * as pdfjsLib from '%(cdn)s/pdf.min.mjs';
window.__pdfjsLoaded = true;
pdfjsLib.GlobalWorkerOptions.workerSrc = '%(cdn)s/pdf.worker.min.mjs';

const PDF_DATA = '__PDF_BASE64__';
// Hash params: #page=N (1-based landing page), #search=term (find the page
// containing the term), #hl=quote (highlight the quote; defaults to search).
const hashParams = new URLSearchParams(location.hash.slice(1));
const PAGE = parseInt(hashParams.get('page') || '0', 10) || 0;
const SEARCH = decodeURIComponent(hashParams.get('search') || '');
const HL = decodeURIComponent(hashParams.get('hl') || '') || SEARCH;

// Normalize for matching: straight/curly quotes, dash variants, collapsed
// whitespace \u2014 PDF extraction and record quotes rarely agree byte-for-byte.
// Print artifacts are folded too, identically on both sides of every
// comparison (norm() is normWithMap().out, so the two cannot drift):
//  - A hyphen, dash, or soft hyphen between word characters is dropped with
//    any spacing around it. PDF.js extracts a line-end hyphen as its own
//    item, so "de-/fense" reads "de - fense"; folded, it meets the draft's
//    "defense", and "self-incrimination" matches however the line broke.
//  - "f" and any run of "i"/"l" after it become "f": the U.S. Reports bound
//    volumes extract the fi and fl ligatures as a bare "f" ("frst",
//    "confict"), and collapsing the whole run gives "conflict" and
//    "confict" the same form whichever pair the ligature took.

// The normalized text with a map from each normalized index back to the
// original index, so a match found in normalized space can be translated
// to original offsets before highlighting.
function normWithMap(s) {
  const fold = { '\\u2018': "'", '\\u2019': "'", '\\u201C': '"',
                 '\\u201D': '"', '\\u2013': '-', '\\u2014': '-',
                 '\\u00a0': ' ' };
  let out = '', map = [], prevSpace = false;
  for (let i = 0; i < s.length; i++) {
    let c = fold[s[i]] || s[i];
    if (c === '-' || c === '\\u00ad') {
      let j = i + 1;
      while (j < s.length && /\\s/.test(s[j])) j++;
      const before = out.endsWith(' ') ? out.slice(0, -1) : out;
      if (j < s.length && /\\w/.test(s[j]) && /\\w$/.test(before)) {
        if (before.length < out.length) { out = before; map.pop(); }
        i = j - 1;
        prevSpace = false;
        continue;
      }
      if (c === '\\u00ad') continue;
    }
    if (c === 'f') {                    // ligature fold: f + any i/l run
      out += 'f'; map.push(i); prevSpace = false;
      while (s[i + 1] === 'i' || s[i + 1] === 'l') i++;
      continue;
    }
    if (/\\s/.test(c)) {
      if (prevSpace) continue;
      c = ' ';
      prevSpace = true;
    } else {
      prevSpace = false;
    }
    out += c;
    map.push(i);
  }
  return { out, map };
}

function norm(s) {
  return normWithMap(s).out;
}

// Find a candidate in normalized text. Bare paragraph-number candidates
// ("9.") only match at a word boundary so "19." and "2019." don't hit.
function findCand(hayNorm, cand) {
  const c = norm(cand);
  if (/^\\d+\\.$/.test(c)) {
    const m = new RegExp('(^|[\\\\s(\\\\[])' + c.replace('.', '\\\\.') + '\\\\s')
      .exec(hayNorm);
    return m ? m.index + m[1].length : -1;
  }
  return hayNorm.indexOf(c);
}

// Some PDFs subset the pilcrow to another glyph, so "[\\u00b614]" extracts as
// "[914]" and a paragraph-pin search finds nothing. Probe the document's own
// text: with no pilcrow anywhere, one character that prefixes a run of
// bracketed numbers ([c1] [c2] [c3] ...) is the pilcrow's stand-in. A
// document that brackets plain numbers ([1] [2] [3], footnote calls) is not
// mangled, whatever runs its two-digit numbers happen to form. Returns the
// stand-in character, or ''.
function probePilcrow(texts) {
  const all = texts.join(' ');
  if (all.indexOf('\\u00b6') > -1) return '';
  if (/\\[1\\]/.test(all) && /\\[2\\]/.test(all) && /\\[3\\]/.test(all)) return '';
  const seen = {};
  const re = /\\[(\\S)(\\d{1,3})\\]/g;
  let m;
  while ((m = re.exec(all))) {
    (seen[m[1]] = seen[m[1]] || new Set()).add(parseInt(m[2], 10));
  }
  let best = '', bestRun = 0;
  for (const ch in seen) {
    let run = 0;
    while (seen[ch].has(run + 1)) run++;
    if (run > bestRun) { best = ch; bestRun = run; }
  }
  return bestRun >= 4 ? best : '';
}

// The paragraph number a set of ||-separated candidates pins, or ''.
function pilcrowPin(cands) {
  for (const c of cands) {
    const m = /\\u00b6\\s*(\\d+)/.exec(c);
    if (m) return m[1];
  }
  return '';
}

// Located pages are remembered for the session, keyed by the PDF's own
// fingerprint and the term: finding a quote in a long document takes
// seconds, and the same pin is reopened many times in a review.
function cacheGet(key) {
  try { return JSON.parse(sessionStorage.getItem(key) || 'null'); }
  catch (e) { return null; }
}
function cachePut(key, value) {
  try { sessionStorage.setItem(key, JSON.stringify(value)); } catch (e) {}
}

const raw = atob(PDF_DATA);
const bytes = new Uint8Array(raw.length);
for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);

const bar = document.getElementById('search-bar');
window.addEventListener('unhandledrejection',
  e => { bar.textContent = 'Error: ' + (e.reason && e.reason.message || e.reason); });

try {
  const pdf = await pdfjsLib.getDocument({ data: bytes }).promise;
  document.getElementById('loading').remove();

  const container = document.getElementById('pages');
  const scale = 1.5;
  const wraps = [];        // page number -> wrapper div
  const rendered = new Set();

  // First page sizes the placeholders so scroll geometry is stable before
  // anything renders; per-page sizes correct themselves at render time.
  const first = await pdf.getPage(1);
  const firstVp = first.getViewport({ scale });

  for (let i = 1; i <= pdf.numPages; i++) {
    const wrap = document.createElement('div');
    wrap.className = 'pgwrap';
    wrap.id = 'page-' + i;
    wrap.style.width = firstVp.width + 'px';
    wrap.style.height = firstVp.height + 'px';
    wrap.innerHTML = '<span class="pgnum">' + i + '</span>';
    container.appendChild(wrap);
    wraps[i] = wrap;
  }

  async function renderPage(i, hlTerm) {
    if (rendered.has(i)) return wraps[i];
    rendered.add(i);
    const page = await pdf.getPage(i);
    const viewport = page.getViewport({ scale });
    const wrap = wraps[i];
    wrap.style.width = viewport.width + 'px';
    wrap.style.height = viewport.height + 'px';
    const canvas = document.createElement('canvas');
    canvas.width = viewport.width;
    canvas.height = viewport.height;
    wrap.appendChild(canvas);
    await page.render({ canvasContext: canvas.getContext('2d'),
                        viewport }).promise;
    if (hlTerm) {
      // Overlay highlight boxes on every text item overlapping the match.
      // hlTerm may hold ||-separated candidates; first hit wins.
      const tc = await page.getTextContent();
      let joined = '', spans = [];
      tc.items.forEach(item => {
        spans.push({ start: joined.length, end: joined.length + item.str.length,
                     item });
        joined += item.str + ' ';
      });
      const nm = normWithMap(joined);
      let at = -1, matched = '';
      for (const cand of hlTerm.split('||')) {
        at = findCand(nm.out, cand);
        if (at > -1) { matched = cand; break; }
      }
      if (at > -1) {
        // Translate the normalized-space match back to original offsets.
        const nEnd = Math.min(at + norm(matched).length, nm.map.length) - 1;
        const end = nm.map[nEnd] + 1;
        at = nm.map[at];
        spans.forEach(sp => {
          if (sp.end <= at || sp.start >= end || !sp.item.str.trim()) return;
          const tx = pdfjsLib.Util.transform(viewport.transform,
                                             sp.item.transform);
          const h = Math.hypot(tx[2], tx[3]);
          const box = document.createElement('div');
          box.className = 'hl-box';
          box.style.left = tx[4] + 'px';
          box.style.top = (tx[5] - h) + 'px';
          box.style.width = (sp.item.width * scale) + 'px';
          box.style.height = (h * 1.15) + 'px';
          wrap.appendChild(box);
        });
        return wrap;
      }
    }
    return wrap;
  }

  // The highlight term can gain a candidate below (a mangled-pilcrow form),
  // so pages rendered later must read it at render time.
  let hlTerm = HL;
  let glyphNote = '';

  // Lazy render pages as they scroll into view.
  const io = new IntersectionObserver(entries => {
    entries.forEach(e => {
      if (e.isIntersecting) renderPage(Number(e.target.id.slice(5)), hlTerm);
    });
  }, { rootMargin: '600px 0px' });
  wraps.forEach(w => { if (w) io.observe(w); });

  // Locate the target page: explicit #page wins; otherwise scan text (no
  // canvas render needed) for the search/highlight term.
  let targetPage = (PAGE >= 1 && PAGE <= pdf.numPages) ? PAGE : 0;
  const term = SEARCH || HL;
  if (!targetPage && term) {
    const cands = term.split('||');
    const cacheKey = 'jetredline-pdf-page:' +
      ((pdf.fingerprints && pdf.fingerprints[0]) || PDF_DATA.length) + ':' + term;
    const hit = cacheGet(cacheKey);
    if (hit && hit.page >= 1 && hit.page <= pdf.numPages) {
      targetPage = hit.page;
      if (hit.alt) { hlTerm = HL + '||' + hit.alt; glyphNote = hit.note || ''; }
    } else {
      // A browser suspends this loop while the tab is in the background, so
      // a viewer opened there looks stalled until it is brought forward. Show
      // how far the scan has got, and say so if it was held up.
      let wasHidden = document.hidden;
      document.addEventListener('visibilitychange',
        () => { if (document.hidden) wasHidden = true; });
      const pageTexts = [];
      let alt = '';
      outer:
      for (let i = 1; i <= pdf.numPages; i++) {
        bar.textContent = 'Searching\\u2026 page ' + i + ' of ' + pdf.numPages +
          (wasHidden ? ' (paused while this tab was in the background)' : '');
        const tc = await (await pdf.getPage(i)).getTextContent();
        const text = norm(tc.items.map(item => item.str).join(' '));
        pageTexts.push(text);
        for (const cand of cands) {
          if (findCand(text, cand) > -1) { targetPage = i; break outer; }
        }
      }
      const pin = targetPage ? '' : pilcrowPin(cands);
      const standIn = pin ? probePilcrow(pageTexts) : '';
      if (standIn) {
        alt = '[' + standIn + pin + ']';
        for (let i = 0; i < pageTexts.length; i++) {
          if (pageTexts[i].indexOf(alt) > -1) { targetPage = i + 1; break; }
        }
        if (targetPage) {
          hlTerm = HL + '||' + alt;
          glyphNote = ' (this PDF\\u2019s text prints \\u00b6 as "' + standIn + '")';
        }
      }
      if (targetPage) {
        cachePut(cacheKey, { page: targetPage, alt: glyphNote ? alt : '',
                             note: glyphNote });
      } else {
        bar.textContent = 'Not found: ' + cands[0];
      }
    }
  }

  if (targetPage) {
    const wrap = await renderPage(targetPage, hlTerm);
    wrap.classList.add('target-page');
    wrap.scrollIntoView({ block: 'start' });
    bar.textContent = 'Page ' + targetPage + ' of ' + pdf.numPages +
      (term ? ' \\u2014 ' + term.split('||')[0] : '') + glyphNote;
    setTimeout(() => wrap.classList.remove('target-page'), 3000);
  } else {
    renderPage(1, hlTerm);
  }
} catch (err) {
  const l = document.getElementById('loading');
  if (l) l.textContent = 'Error loading PDF: ' + err.message;
  else bar.textContent = 'Error: ' + err.message;
}
</script>
</body>
</html>
"""


def _pdfjs_viewer_template(cdn: str | None = None) -> str:
    """The viewer page for one embedded PDF, bound to a CDN base."""
    base = _pdfjs_cdn(cdn)
    return _PDFJS_VIEWER_TEMPLATE_RAW % {
        "cdn": base,
        "cdnhost": urlparse(base).netloc or base,
    }


def _nd_direct_url(local_path: str | None) -> str | None:
    """Derive an ndcourts.gov search URL from a local markdown path.

    If local_path matches the ND opinion pattern (e.g. 2017ND196.md),
    returns the search URL that reliably finds the opinion on ndcourts.gov.
    """
    if not local_path:
        return None
    m = _ND_LOCAL_PATH_RE.search(local_path)
    if not m:
        return None
    tag = m.group(1)  # e.g. "2017ND196"
    year_m = re.match(r"(\d{4})ND(\d+)", tag)
    if not year_m:
        return None
    return (
        f"https://www.ndcourts.gov/supreme-court/opinions"
        f"?cit1={year_m.group(1)}&citType=ND&cit2={year_m.group(2)}"
        f"&pageSize=10&sortOrder=1"
    )


# ---------------------------------------------------------------------------
# ndlaw.org — one reading surface for every ND authority
# ---------------------------------------------------------------------------

# ndlaw.org resolves any ND citation — opinions, N.D.C.C., the Constitution,
# court rules, the administrative code — from free text at /cite/<citation>.
# We hand it the citation rather than building canonical paths here: the server
# runs jetcite itself, and the canonical form is era-dependent for opinions
# (a post-1997 case answers to its neutral cite, not its N.W.2d parallel), so
# a URL grammar duplicated on this side would drift out of sync.
_NDLAW_DEFAULT_BASE = "https://ndlaw.org"


def _ndlaw_url(citation: str | None, pin_anchor: str | None,
               base: str = _NDLAW_DEFAULT_BASE,
               page_anchor: str | None = None) -> str | None:
    """Resolver URL for an ND citation, with the pinpoint as a fragment.

    The fragment survives the resolver's 301: a browser reattaches the
    original fragment when the redirect target carries none (RFC 7231
    §7.1.2), so ``/cite/2020%20ND%2030#p14`` lands on ¶ 14 of ``/2020ND30``.
    Verified in Chrome against a local instance (2026-07-31): final URL
    ``/2020ND30#p14``, scrolled to the ``[¶14]`` marker.

    Only opinions get a fragment — ``#p{n}`` matches the ¶ anchors ndlaw
    renders in opinion bodies, and ``#star{n}`` matches the star-page anchors
    it renders for pre-neutral-cite opinions (page pins like "at 776").
    Provision pages have no subsection anchors, and the resolver drops the
    subdivision, so a fragment there would scroll nowhere.
    """
    if not citation:
        return None
    url = f"{base.rstrip('/')}/cite/{quote(citation, safe='')}"
    if pin_anchor:
        url += f"#p{pin_anchor}"
    elif page_anchor:
        url += f"#star{page_anchor}"
    return url


_SOURCE_PARA_RE = re.compile(r"\[¶\s*(\d+)\]")


def _source_paragraphs(markdown: str) -> set[int]:
    """The ¶ numbers a cached opinion's text carries as ``[¶N]`` markers."""
    return {int(n) for n in _SOURCE_PARA_RE.findall(markdown)}


_PIN_SPAN = r"\*?(\d+)(?:\s*[-–—]\s*[¶*]?\s*(\d+))?"
_PIN_SPAN_RE = re.compile(_PIN_SPAN)
_LEDGER_SPAN_RE = re.compile(r"\s*(?:¶{1,2}|at|pp?\.)?\s*" + _PIN_SPAN + r"\s*")


def _pin_span(value, whole: bool = False) -> tuple[int, int] | None:
    """The first and last number a pinpoint names: "¶ 7-9" -> (7, 9).

    One number is a range of itself. A shortened end is filled out ("776-77"
    -> 776, 777), and an end before its start is dropped. ``whole`` accepts
    only a value that is nothing but a pinpoint, for reading a ledger key.
    """
    s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", str(value or ""))
    m = _LEDGER_SPAN_RE.fullmatch(s) if whole else _PIN_SPAN_RE.search(s)
    if not m:
        return None
    first, last = m.group(1), m.group(2) or m.group(1)
    if len(last) < len(first):
        last = first[:-len(last)] + last
    return int(first), max(int(first), int(last))


def _span_label(first: int, last: int, para: bool = True) -> str:
    """"¶ 7", "¶¶ 7-9"; for pages "page 776", "pages 776-777"."""
    if first == last:
        return f"¶ {first}" if para else f"page {first}"
    return f"{'¶¶' if para else 'pages'} {first}-{last}"


def _missing_pin_note(pin_anchor: str | None, paras: set[int] | None,
                      pin_last: int | None = None) -> str | None:
    """Say so when a ¶ pinpoint is not in the authority's own text.

    A pin to ¶ 14 of an opinion that ends at ¶ 13 gives the source pane no
    anchor to scroll to, and the reader is left at the top with nothing to
    say the paragraph does not exist. Reported only when the cached text
    settles it: the pin lies past the last numbered paragraph, or the text's
    numbering runs 1..N unbroken and the pin is not in it. A text with gaps
    in its own markers proves nothing about a paragraph inside the gap.

    ``pin_last`` is the end of a range. A range that starts inside the opinion
    and runs past its end can still be shown, but not all of it exists.
    """
    if not pin_anchor or not paras or not pin_anchor.isdigit():
        return None
    n, last = int(pin_anchor), max(paras)
    end = max(n, pin_last or n)
    if end > n and end > last:
        gone = _span_label(max(n, last + 1), end)
        verb = "is" if gone.startswith("¶ ") else "are"
        return (f"{gone} {verb} not in this opinion: its text ends at "
                f"¶ {last}. The draft cites {_span_label(n, end)}; check the "
                "paragraph numbers.")
    if n in paras:
        return None
    if n > last or (n >= 1 and len(paras) == last):
        return (f"¶ {n} is not in this opinion: its text ends at ¶ {last}. "
                "The pinpoint cannot be shown; check the paragraph number.")
    return None


def _ndlaw_eligible(cite: dict, meta: dict) -> bool:
    """Whether ndlaw.org can serve this citation.

    Two signals, both positive proof — never a guess. An ineligible citation
    simply keeps the old panes; a wrong guess would iframe ndlaw's 404 page in
    place of the authority, which is worse than not offering the copy.

    1. ``jurisdiction == "nd"`` — ND neutral cites and all four provision
       corpora (N.D.C.C., N.D.A.C., Constitution, court rules).
    2. An ``ndlaw_export`` metadata entry, which exists only for citations
       resolved against the ND corpus.

    Signal 2 is what covers pre-1997 ND cases: they are cited to N.W. or
    N.W.2d, which jetcite classifies as a regional reporter with jurisdiction
    ``us`` — correct, the reporter is regional. The reporter alone cannot
    stand in, because N.W.2d also carries six other states.

    The same metadata file also holds entries that did not come from the
    corpus: a local PDF named for an out-of-state opinion, say. Those carry
    another ``via`` and prove nothing about ndlaw.
    """
    return (cite.get("jurisdiction") == "nd"
            or bool(meta) and meta.get("via", "ndlaw") == "ndlaw")


_ND_OPINION_PDF_RE = re.compile(r"/supreme-court/opinions/\d+$")


def _needs_pdfjs_viewer(url: str, pinpoint: str | None) -> bool:
    """Check if a citation URL should use the PDF.js viewer with search."""
    if not url or not pinpoint:
        return False
    # Already has a named destination — browser handles it
    if "#nameddest=" in url:
        return False
    # Only direct ndcourts.gov opinion PDFs — a search URL (?cit1=...) serves
    # HTML, which would break the PDF.js viewer
    parsed = urlparse(url)
    return (parsed.netloc in ("www.ndcourts.gov", "ndcourts.gov")
            and bool(_ND_OPINION_PDF_RE.search(parsed.path)))


def _pinpoint_search_term(pinpoint: str | None) -> str:
    """Convert a pinpoint like '¶ 15' to a PDF search term like '[¶15]'.

    Page pins ("at 627") return no term: the ndcourts PDFs this searches are
    ¶-numbered opinions, and searching a bare page number would land on
    arbitrary digits.
    """
    if not pinpoint or "¶" not in pinpoint:
        return ""
    m = re.search(r"\d+", pinpoint)
    if not m:
        return ""
    return f"[¶{m.group(0)}]"


def _download_pdf(url: str, dest: Path, timeout: int = 15) -> bool:
    """Download a PDF to dest. Returns True on success."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "jetredline-cite-review/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            dest.write_bytes(resp.read())
        return True
    except Exception as e:
        print(f"  Warning: could not download {url}: {e}", file=sys.stderr)
        return False


def _local_trust(local_path: str) -> dict:
    """What a file in the run's sources directory may be relied on for.

    The pane shows the text either way — it is still the opinion a reviewer
    wants to read. What changes is the badge: a file fetched through a
    pairing this draft asserted cannot stand as verification of that pairing,
    and a reviewer looking at the source pane deserves to be told which kind
    of file they are looking at.
    """
    try:
        from cite_check import source_trust
        return source_trust(local_path)
    except Exception:
        return {"origin": "unknown", "confirms": False, "pairing_basis": None,
                "fetched": None}


def _read_local_markdown(local_path: str | None) -> str | None:
    """Read the full markdown file for a citation. Returns None if unavailable."""
    if not local_path:
        return None
    p = Path(local_path).expanduser()
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return text if text.strip() else None


# Lightweight markdown → HTML for legal texts
_MD_HEADING = re.compile(r"^(#{1,4})\s+(.*)", re.MULTILINE)
_MD_PARA_MARKER = re.compile(r"\[¶\s*(\d+)\]")
# West star pagination in opinion markdown: [*774] marks where
# reporter page 774 begins.
_MD_STAR_PAGE = re.compile(r"\[\*(\d+)\]")
_MD_SECTION = re.compile(r"§\s*([\d\w.-]+)")
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_ITALIC = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
_MD_BLOCKQUOTE_LINE = re.compile(r"^>\s?(.*)", re.MULTILINE)


_FM_KEY_RE = re.compile(r"^([A-Za-z_][\w-]*):\s*(.*)$")


def _split_frontmatter(md: str) -> tuple[dict, str]:
    """Split a leading YAML frontmatter block off corpus-exported markdown.

    Parses only the simple subset the ndlaw corpus emits: top-level
    ``key: value`` scalars (optionally double-quoted) and one-level lists
    of scalars. Returns ({}, md) untouched when no block is present or a
    line doesn't parse — never guesses.
    """
    lines = md.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, md
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return {}, md
    meta: dict = {}
    key = None
    for raw in lines[1:end]:
        item = raw.strip()
        if not item:
            continue
        if item.startswith("- ") and key is not None and isinstance(meta.get(key), list):
            meta[key].append(item[2:].strip().strip('"'))
            continue
        m = _FM_KEY_RE.match(item)
        if not m:
            return {}, md
        key = m.group(1)
        val = m.group(2).strip().strip('"')
        # A bare "key:" introduces a list; a valued line is a scalar.
        meta[key] = val if val else []
    return meta, "\n".join(lines[end + 1:])


def _frontmatter_card(meta: dict) -> str:
    """Render parsed frontmatter as a metadata header card for the source pane."""
    title = meta.get("title") or meta.get("title_full")
    if not title:
        return ""
    parts = ['<div class="src-meta-card">',
             f'<div class="src-meta-title">{html.escape(str(title))}</div>']
    full = meta.get("title_full")
    if full and full != title:
        parts.append(f'<div class="src-meta-line">{html.escape(str(full))}</div>')
    court_line = " · ".join(
        str(v) for v in (meta.get("court"), meta.get("date_filed"),
                         meta.get("docket_number")) if v)
    if court_line:
        parts.append(f'<div class="src-meta-line">{html.escape(court_line)}</div>')
    cites = meta.get("citations")
    if isinstance(cites, str):
        cites = [cites] if cites else []
    if cites:
        parts.append('<div class="src-meta-line">'
                     + html.escape(" · ".join(str(c) for c in cites)) + '</div>')
    judges = meta.get("judges")
    if judges:
        parts.append('<div class="src-meta-line">Judges: '
                     + html.escape(str(judges)) + '</div>')
    parts.append('</div>')
    return "\n".join(parts)


def _md_to_html(md: str) -> str:
    """Convert legal markdown to HTML with anchors for pinpoint navigation.

    A leading YAML frontmatter block (ndlaw corpus court-archive exports)
    renders as a metadata header card instead of literal text.
    """
    frontmatter, md = _split_frontmatter(md)
    lines = md.split("\n")
    out: list[str] = []
    in_blockquote = False
    in_para = False

    def _inline(text: str) -> str:
        text = html.escape(text)
        # Star-page markers first, with the asterisk written as &#42; so the
        # bold/italic passes can't pair asterisks across two markers.
        text = _MD_STAR_PAGE.sub(
            r'<span class="star-anchor" id="pg-\1">[&#42;\1]</span>', text
        )
        text = _MD_BOLD.sub(r"<strong>\1</strong>", text)
        text = _MD_ITALIC.sub(r"<em>\1</em>", text)
        # Add anchors for ¶ markers
        text = _MD_PARA_MARKER.sub(
            r'<span class="para-anchor" id="pin-\1">[¶\1]</span>', text
        )
        # Add anchors for § section numbers
        text = _MD_SECTION.sub(
            lambda m: (
                f'<span class="sec-anchor" id="sec-{m.group(1).rstrip(".")}">'
                f'§\u00a0{m.group(1)}</span>'
            ),
            text,
        )
        return text

    for line in lines:
        stripped = line.strip()

        # Headings
        hm = _MD_HEADING.match(stripped)
        if hm:
            if in_para:
                out.append("</p>")
                in_para = False
            if in_blockquote:
                out.append("</blockquote>")
                in_blockquote = False
            level = min(len(hm.group(1)), 4)
            out.append(f"<h{level}>{_inline(hm.group(2))}</h{level}>")
            continue

        # Blockquote lines
        bqm = _MD_BLOCKQUOTE_LINE.match(line)
        if bqm:
            if in_para:
                out.append("</p>")
                in_para = False
            if not in_blockquote:
                out.append("<blockquote>")
                in_blockquote = True
            out.append(_inline(bqm.group(1)) + "<br>")
            continue

        # End blockquote on non-quote line
        if in_blockquote and not bqm:
            out.append("</blockquote>")
            in_blockquote = False

        # Blank line → end paragraph
        if not stripped:
            if in_para:
                out.append("</p>")
                in_para = False
            continue

        # Regular text → paragraph
        if not in_para:
            out.append("<p>")
            in_para = True
        else:
            out.append(" ")
        out.append(_inline(stripped))

    if in_para:
        out.append("</p>")
    if in_blockquote:
        out.append("</blockquote>")

    card = _frontmatter_card(frontmatter)
    return (card + "\n" if card else "") + "\n".join(out)


def _generate_pdfjs_viewers(enriched: list[dict], output_path: Path,
                            local_only: bool = False) -> dict[str, str]:
    """Download opinion PDFs and generate self-contained PDF.js viewer HTML files.

    Returns a mapping of original URL → relative path to viewer HTML file.
    When local_only is True, skips all web downloads.
    """
    viewers: dict[str, str] = {}
    if local_only:
        return viewers

    urls_seen: set[str] = set()

    # Collect unique URLs needing viewers
    needs_viewer = []
    for c in enriched:
        url = c.get("url") or ""
        if url in urls_seen:
            continue
        # Skip if we already have local text for this citation
        if c.get("local_exists"):
            continue
        if _needs_pdfjs_viewer(url, c.get("pinpoint")):
            urls_seen.add(url)
            needs_viewer.append(c)

    if not needs_viewer:
        return viewers

    pdf_dir = output_path.parent / (output_path.stem + "_pdfs")
    pdf_dir.mkdir(exist_ok=True)

    for c in needs_viewer:
        url = c["url"]
        normalized = c.get("normalized", "opinion").replace(" ", "")
        pdf_file = pdf_dir / f"{normalized}.pdf"

        print(f"  Downloading {url} ...", file=sys.stderr)
        if not _download_pdf(url, pdf_file):
            continue

        pdf_b64 = base64.b64encode(pdf_file.read_bytes()).decode("ascii")

        viewer_html = _pdfjs_viewer_template().replace("__PDF_BASE64__", pdf_b64)

        viewer_file = pdf_dir / f"{normalized}.html"
        viewer_file.write_text(viewer_html, encoding="utf-8")

        # Clean up the intermediate PDF file
        pdf_file.unlink(missing_ok=True)

        # Relative path from output HTML to viewer. as_posix(), never str():
        # on Windows a bare str() yields `..._pdfs\\R370_-_Judgment.html`, and
        # while Chrome normalizes backslashes in a file: URL, that is not
        # spec-guaranteed and breaks on any other engine or over http://.
        viewers[url] = viewer_file.relative_to(output_path.parent).as_posix()

    return viewers


# ---------------------------------------------------------------------------
# Factual-assertion review (Pass 4 facts ledger) and local-PDF sources
# ---------------------------------------------------------------------------

def _normalize_result(raw: str | None) -> str:
    """Collapse Pass 4 result phrasings to verified/discrepancy/unverified."""
    s = (raw or "").strip().lower()
    if "discrep" in s:
        return "discrepancy"
    if s.startswith("verif"):
        return "verified"
    return "unverified"


# --- Composite facts: evidence tables and the support check ----------------
#
# "Doe appeared at six hearings before three judges" is not proved by one
# passage, or by three. A claim that counts things needs one piece of evidence
# per thing counted; a claim that something never happened needs to say where
# it was looked for. The ledger carries that as an ``evidence`` table, the page
# renders it beside the PDF, and ``_support_check`` warns when a counted claim
# arrives with fewer sources than it counts.

_SRC_KEYS = ("raw", "item", "file", "page", "para_pin", "quote", "time")


def _cell_source(cell: dict, label: str) -> dict | None:
    """The source object an evidence cell carries, or None if it cites none."""
    src = {k: cell[k] for k in _SRC_KEYS if cell.get(k) not in (None, "")}
    if not (src.get("item") or src.get("file") or src.get("raw")):
        return None
    if not src.get("raw"):
        page = src.get("page")
        src["raw"] = str(src.get("item") or src.get("file")) + (
            f", p. {page}" if isinstance(page, int) else "")
    src["_label"] = f"{src['raw']} — {label}"
    return src


def _normalize_evidence(raw, ledger_sources: list[dict]):
    """Validate a claim's ``evidence`` table.

    Returns ``(evidence, sources)``. ``sources`` is the flat list the rest of
    the pipeline resolves and renders: one entry per cell that cites a source,
    in row order, then the completeness source, then any ledger source the
    table does not already carry. Each cell records its index into that list
    (``src``), which is how the page ties a table cell to a PDF. A malformed
    table yields ``(None, ledger_sources)``: the fact then renders as before.
    """
    if not isinstance(raw, dict):
        return None, ledger_sources
    rows_in = [r for r in raw.get("rows") or [] if isinstance(r, dict)]
    if not rows_in:
        return None, ledger_sources
    kind = str(raw.get("kind") or "count").strip().lower()
    if kind not in ("count", "absence"):
        kind = "count"
    columns = [str(c).strip() for c in raw.get("columns") or []
               if str(c).strip()]
    for r in rows_in:
        cells = r.get("cells")
        if isinstance(cells, dict):
            for k in cells:
                if str(k).strip() and str(k).strip() not in columns:
                    columns.append(str(k).strip())
    if not columns:
        return None, ledger_sources

    sources: list[dict] = []
    rows = []
    for n, r in enumerate(rows_in, 1):
        label = str(r.get("label") or n).strip()
        cells_in = r.get("cells") if isinstance(r.get("cells"), dict) else {}
        cells_in = {str(k).strip(): v for k, v in cells_in.items()}
        cells = []
        for col in columns:
            c = cells_in.get(col)
            if isinstance(c, str):
                c = {"value": c}
            if not isinstance(c, dict):
                cells.append(None)
                continue
            src = _cell_source(c, f"{label} · {col}")
            idx = None
            if src:
                idx = len(sources)
                sources.append(src)
            strength = str(c.get("strength") or "").strip().lower()
            cells.append({
                "value": str(c.get("value") or "").strip(),
                "strength": strength if strength in ("direct", "inferred")
                else "",
                "src": idx,
            })
        rows.append({"label": label, "cells": cells})

    completeness = None
    c = raw.get("completeness")
    if isinstance(c, str):
        c = {"basis": c}
    if isinstance(c, dict) and (c.get("basis") or c.get("item")
                                or c.get("file")):
        src = _cell_source(c, "completeness")
        idx = None
        if src:
            idx = len(sources)
            sources.append(src)
        completeness = {"basis": str(c.get("basis") or "").strip(),
                        "src": idx}

    def _key(s):
        return (s.get("item"), s.get("file"), s.get("page"), s.get("quote"))
    seen = {_key(s) for s in sources}
    for s in ledger_sources:
        if _key(s) not in seen:
            seen.add(_key(s))
            sources.append(s)

    expected = raw.get("expected")
    if isinstance(expected, bool) or not isinstance(expected, int) \
            or expected < 1:
        expected = None
    return {
        "kind": kind,
        "expected": expected,
        "unit": str(raw.get("unit") or "").strip(),
        "columns": columns,
        "rows": rows,
        "completeness": completeness,
        "searched": str(raw.get("searched") or "").strip(),
    }, sources


_NUM_WORDS = {w: n for n, w in enumerate(
    ("two three four five six seven eight nine ten eleven twelve thirteen "
     "fourteen fifteen sixteen seventeen eighteen nineteen twenty").split(), 2)}
# Things a record proves one at a time. Kept short on purpose: "seven years"
# and "two counts" are terms of a sentence and a charge, not elements a
# reviewer would look up one by one, and a warning that fires on those would
# teach the reader to ignore it.
_COUNT_NOUNS = (
    "hearings|appearances|judges|occasions|times|continuances|motions|"
    "requests|orders|notices|letters|filings|witnesses|exhibits|affidavits|"
    "transcripts|conferences|trials|attempts|warnings|payments|visits|"
    "incidents|meetings|calls|objections")
_COUNT_RE = re.compile(
    r"\b(" + "|".join(_NUM_WORDS) + r"|\d{1,2})\s+(?:[a-z'’-]+\s+){0,2}?("
    + _COUNT_NOUNS + r")\b", re.IGNORECASE)
_UNIVERSAL_RE = re.compile(
    r"\b(?:at (?:any|no|every|each) (?:hearing|time|point|stage)|never|"
    r"(?:no one|nobody) (?:raised|objected|requested|asked|moved|suggested|"
    r"filed|mentioned|questioned)|not once|"
    r"in (?:any|every) (?:filing|hearing))\b",
    re.IGNORECASE)
# A negative inside reported speech ("told the court he never ...") is proved
# by the passage that reports it, not by a search of the record.
_SPEECH_RE = re.compile(
    r"\b(?:said|told|stated|testified|answered|claimed|argued|argues|"
    r"asserted|asserts|contends|contended)\b", re.IGNORECASE)


def _support_kind(result_label: str, evidence: dict | None) -> str | None:
    """How a verified result was reached: enumerated, sampled, or absence."""
    s = (result_label or "").lower()
    if "sampl" in s:
        return "sampled"
    if "absence" in s:
        return "absence"
    if "enumerat" in s:
        return "enumerated"
    if evidence:
        return "absence" if evidence["kind"] == "absence" else "enumerated"
    return None


def _support_check(fact: dict) -> str | None:
    """Say why a verified composite claim is under-supported, or None.

    Mechanical and deliberately conservative: it can show that a claim counts
    more than the ledger cites, never that the cited passages are right.
    """
    if fact.get("result") != "verified":
        return None
    ev = fact.get("evidence")
    if ev:
        n, exp = len(ev["rows"]), ev["expected"]
        if exp and n < exp:
            return (f"the claim counts {exp} {ev['unit'] or 'element'}(s); "
                    f"the evidence table has {n} row(s)")
        empty = sum(1 for r in ev["rows"] for c in r["cells"]
                    if c is None or c["src"] is None)
        if empty:
            return f"{empty} evidence cell(s) cite no source"
        if ev["kind"] == "absence" and not ev["searched"]:
            return "an absence claim that does not say what was searched"
        return None
    label = (fact.get("result_label") or "").lower()
    if "sampl" in label or "absence" in label or "enumerat" in label:
        return None  # the ledger already says how far its support goes
    claim = fact.get("claim") or ""
    sources = fact.get("sources") or []
    best = None
    for m in _COUNT_RE.finditer(claim):
        tok = m.group(1).lower()
        n = _NUM_WORDS.get(tok) or (int(tok) if tok.isdigit() else 0)
        if n >= 2 and (best is None or n > best[0]):
            best = (n, m.group(1), m.group(2))
    if best and len(sources) < best[0]:
        return (f"the claim counts {best[1]} {best[2]}; the ledger cites "
                f"{len(sources)} source(s) and has no evidence table")
    m = _UNIVERSAL_RE.search(claim)
    if m and not _SPEECH_RE.search(claim[:m.start()]):
        return (f"a negative or universal claim (“{m.group(0)}”) "
                "reported as plain Verified; the ledger does not say what "
                "was searched")
    return None


def _load_facts(path: Path) -> list[dict]:
    """Load and normalize the Pass 4 facts ledger.

    Tolerates either a bare array or {"claims": [...]}. Each claim keeps its
    raw result phrasing in result_label; result is the normalized enum.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    claims = raw.get("claims") if isinstance(raw, dict) else raw
    facts = []
    for c in claims or []:
        if not isinstance(c, dict) or not c.get("claim"):
            continue
        sources = [s for s in c.get("sources") or [] if isinstance(s, dict)]
        evidence, sources = _normalize_evidence(c.get("evidence"), sources)
        fact = {
            "para": str(c.get("para") or "").strip(),
            "claim": str(c["claim"]).strip(),
            "draft_quote": (c.get("draft_quote") or "").strip(),
            "result": _normalize_result(c.get("result")),
            "result_label": (c.get("result") or "").strip() or "unverified",
            "note": (c.get("note") or "").strip(),
            "sources": sources,
            "evidence": evidence,
        }
        fact["support"] = (_support_kind(fact["result_label"], evidence)
                           if fact["result"] == "verified" else None)
        fact["support_warning"] = _support_check(fact)
        if (evidence and evidence["expected"]
                and len(evidence["rows"]) < evidence["expected"]
                and fact["support"] == "enumerated"):
            fact["support"] = "sampled"  # fewer rows than counted is a sample
        facts.append(fact)
    return facts


#: Authority kinds the ledger may declare. Anything else falls back to "other";
#: the value is a label, not a behavioural switch, so an unknown one is
#: cosmetic rather than fatal.
_AUTHORITY_KINDS = frozenset({
    "journal", "treatise", "periodical", "constitution", "statute",
    "archival", "slip-op", "brief", "other",
})


def _load_authorities(path: Path) -> list[dict]:
    """Load and normalize a supplied-authorities ledger (Pass 3D).

    A *supplied authority* is a source the draft relies on that jetcite cannot
    recognize as a citation — a convention journal, a treatise, a periodical in
    an obsolete abbreviation, an archival document — for which a copy exists in
    the project directory. `sources.json`'s `pdf` field cannot reach these,
    because it is keyed by citation string and there is no citation to key on.

    The ``sources`` entries deliberately share the Pass 4 facts shape
    (``raw`` / ``file`` / ``item`` / ``page`` / ``quote``) so that resolution,
    viewer generation, and page/quote anchoring all reuse one code path.

    Tolerates a bare array or {"authorities": [...]}.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    items = raw.get("authorities") if isinstance(raw, dict) else raw
    out = []
    for a in items or []:
        if not isinstance(a, dict):
            continue
        title = str(a.get("title") or "").strip()
        if not title:
            continue
        kind = str(a.get("kind") or "other").strip().lower()
        if kind not in _AUTHORITY_KINDS:
            kind = "other"
        out.append({
            "title": title,
            # Sidebar label; falls back to the title, trimmed by CSS.
            "short": (a.get("short") or "").strip() or title,
            "authority_kind": kind,
            "author": (a.get("author") or "").strip(),
            "volume": str(a.get("volume") or "").strip(),
            "year": str(a.get("year") or "").strip(),
            "para": str(a.get("para") or "").strip(),
            "draft_quote": (a.get("draft_quote") or "").strip(),
            "proposition": (a.get("proposition") or "").strip(),
            "result": _normalize_result(a.get("result")),
            "result_label": (a.get("result") or "").strip() or "unverified",
            "note": (a.get("note") or "").strip(),
            "via": (a.get("via") or "").strip() or "supplied",
            "sources": [s for s in a.get("sources") or [] if isinstance(s, dict)],
        })
    return out


def _load_manifest(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
    except (OSError, ValueError):
        return []


_RECORD_ITEM_RE = re.compile(r"^R\.?\s*(\d+)$", re.IGNORECASE)

#: A bare number is only a record item if something else says so — the `raw`
#: ref reads "R785, p. 50". Pass 4 ledgers routinely store `item` as bare
#: digits while the R lives only in `raw`, which silently cost 27 of 27
#: record references in one production run.
_BARE_ITEM_RE = re.compile(r"^(\d+)$")
_RAW_RECORD_RE = re.compile(r"^R\.?\s*(\d+)\b", re.IGNORECASE)


def _candidate_manifests(base_dir: Path) -> list[Path]:
    """manifest.json paths to try, nearest first.

    The case dir, then any immediate subdirectory. Sorted for determinism,
    with conventional names first so `briefs/manifest.json` wins over an
    unrelated sibling.
    """
    out = []
    top = base_dir / "manifest.json"
    if top.exists():
        out.append(top)
    preferred = ("briefs", "brief", "pdfs", "documents", "docs")
    try:
        subs = sorted((d for d in base_dir.iterdir() if d.is_dir()),
                      key=lambda d: (d.name.lower() not in preferred,
                                     d.name.lower()))
    except OSError:
        return out
    for d in subs:
        if d.name.startswith(".") or d.name.startswith("__"):
            continue
        m = d / "manifest.json"
        if m.exists():
            out.append(m)
    return out


# File hints already reported as an unsupported type, so a file cited by
# twenty facts warns once.
_UNSUPPORTED_WARNED: set[str] = set()


def _resolve_fact_source(src: dict, record_dir: Path | None,
                         manifest: list[dict], base_dir: Path,
                         manifest_dir: Path | None = None) -> Path | None:
    """Resolve one facts-ledger source ref to a file on disk.

    Order: explicit file hint -> record item (R243 -> 'R243 - *.pdf' in the
    record dir) -> docket number via the manifest -> name fragment matched
    against manifest filenames, then against PDFs in the project dir.
    Manifest filenames resolve against the manifest's own directory.

    The result is a PDF, or — for a recording — a transcript or the media
    file itself; ``_media.source_kind`` tells them apart. A ``file`` hint of
    any other type is refused with a warning and resolution falls through,
    so the PDF viewer is never handed bytes that are not a PDF.
    """
    manifest_dir = manifest_dir or base_dir
    hint = src.get("file")
    if hint:
        p = Path(hint)
        if not p.is_absolute():
            p = base_dir / p
        if p.exists():
            kind = _media.source_kind(p)
            if kind == "pdf":
                return p
            if kind == "transcript":
                # A text sidecar of a PDF ('R74 - Order.txt') means the PDF.
                return _media.sibling_pdf(p) or p
            if kind == "media":
                return _media.sibling_transcript(p) or p
            if str(p) not in _UNSUPPORTED_WARNED:
                _UNSUPPORTED_WARNED.add(str(p))
                print(f"  Warning: fact source {p.name} is neither a PDF nor "
                      "a transcript or recording; not embedded.",
                      file=sys.stderr)

    item = (src.get("item") or src.get("raw") or "").strip()
    raw = (src.get("raw") or "").strip()
    head = item.split(",")[0].strip()
    m = _RECORD_ITEM_RE.match(head)
    if not m:
        # `item` may hold bare digits ("785") with the R only in `raw`
        # ("R785, p. 50"). Trust the pair, not either half alone: a bare
        # number by itself is ambiguous with a docket id, so require `raw`
        # to name the same record item.
        bare = _BARE_ITEM_RE.match(head)
        raw_m = _RAW_RECORD_RE.match(raw)
        if bare and raw_m and bare.group(1) == raw_m.group(1):
            m = raw_m
    if m and record_dir and record_dir.is_dir():
        # Accept both item-naming styles: 'R243 - Title.pdf' (the documented
        # form) and 'R243-Title.pdf' (what splitmarks' sanitize_filename
        # emits, which collapses ' - ' to '-'). In both globs the literal
        # dash boundary keeps R24 from matching R243.
        matches = (sorted(record_dir.glob(f"R{m.group(1)} - *.pdf"))
                   or sorted(record_dir.glob(f"R{m.group(1)}-*.pdf"))
                   or sorted(record_dir.glob(f"R{m.group(1)}_*.pdf")))
        if matches:
            return matches[0]
        # No PDF: the item may be a recording ('R75_Smith_BWC.mp4'), shown
        # through its transcript when one sits beside it.
        media = _media.find_media(m.group(1), [record_dir, base_dir])
        if media:
            return _media.sibling_transcript(media) or media
        cues = _media.find_cue_transcript(m.group(1), [record_dir, base_dir])
        if cues:
            return cues

    token = item.split(",")[0].split("¶")[0].strip().rstrip(".")
    if token.isdigit() and manifest:
        want = int(token)
        for e in manifest:
            if e.get("docketId") == want and e.get("filename"):
                p = manifest_dir / e["filename"]
                if p.exists():
                    return p

    # Both sides go through the same normalizer: runs of anything that is
    # not a letter or digit collapse to one hyphen. The earlier asymmetric
    # form (needle: space->hyphen then strip; haystack: strip only) turned
    # "Brief - Appellee" into "brief---appellee" against a haystack of
    # "brief-appelleepdf" and never matched ordinary brief filenames.
    frag = _norm_frag(token)
    for e in manifest:
        fn = e.get("filename") or ""
        if _frag_matches(frag, Path(fn).stem):
            p = manifest_dir / fn
            if p.exists():
                return p
    for p in sorted(base_dir.glob("*.pdf")):
        if _frag_matches(frag, p.stem):
            return p
    return None


def _frag_matches(frag: str, stem: str) -> bool:
    """Does a source label identify this filename?

    Four characters or more match as a substring — long enough that a
    coincidence is unlikely. Exactly three must match a whole hyphen-delimited
    token, so "ROA" (Register of Actions) finds ``R12 - ROA.pdf`` without also
    claiming ``Broad-Order.pdf``; the older flat four-character floor could not
    resolve a three-letter label at all. Anything shorter never matches: a
    two-character token collides with too much to be evidence of anything.
    """
    hay = _norm_frag(stem)
    if len(frag) >= 4:
        return frag in hay
    if len(frag) == 3:
        return frag in hay.split("-")
    return False


def _norm_frag(s: str) -> str:
    """Filename/ref normalizer for fragment matching: lowercase, any run of
    non-alphanumerics becomes a single hyphen, ends trimmed."""
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _is_record_ref(src: dict) -> bool:
    """True when a facts-ledger source ref names a district-court record item
    (R243 / "R. 243" in ``item``, or bare digits corroborated by ``raw``)."""
    item = (src.get("item") or src.get("raw") or "").strip()
    raw = (src.get("raw") or "").strip()
    head = item.split(",")[0].strip()
    if _RECORD_ITEM_RE.match(head):
        return True
    bare = _BARE_ITEM_RE.match(head)
    raw_m = _RAW_RECORD_RE.match(raw)
    return bool(bare and raw_m and bare.group(1) == raw_m.group(1))


def _viewer_name(pdf_path: Path, taken: set[str]) -> str:
    """Stable, filesystem-safe sidecar name for a source PDF's viewer.

    The collision suffix is ``_N``, not ``~N``: Cowork's commit path refuses
    names containing ``~``, which left a viewer undeliverable.
    """
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", pdf_path.stem).strip("_") or "doc"
    name = stem[:60]
    n = 1
    while name in taken:
        n += 1
        name = f"{stem[:56]}_{n}"
    taken.add(name)
    return name


def _relative_link(p: Path, output_path: Path) -> str:
    try:
        rel = os.path.relpath(p, output_path.parent.resolve())
    except ValueError:  # different drive (Windows)
        return p.as_uri()
    return rel.replace(os.sep, "/")


def _generate_local_pdf_viewers(pdf_paths: list[Path], output_path: Path,
                                link_pdfs: bool = False,
                                asset_budget: int | None = None
                                ) -> dict[str, str]:
    """Map each unique source PDF to an embeddable URL.

    Default: a base64 PDF.js sidecar viewer (quote highlighting, exact-page
    landing, any browser). --link-pdfs: a relative file URL for a native
    iframe — zero-copy, but no quote highlight and #page support varies.
    Keys are absolute path strings.

    Embedded viewers are pooled: two paths with identical bytes (a re-run's
    extract beside a hand-made one, a copy in two directories) share one
    sidecar. ``asset_budget`` caps the total *source* bytes embedded (base64
    inflates each by about a third); files are embedded smallest-first so the
    cap costs as few viewers as possible, and anything over the cap degrades
    to a relative link — reported, never silent.
    """
    out: dict[str, str] = {}
    uniq: list[Path] = []
    for p in pdf_paths:
        rp = p.resolve()
        if str(rp) not in out and rp not in uniq:
            # PDF.js shows "Invalid PDF structure" for anything else; a
            # transcript or recording has its own viewer (media_sources).
            if rp.exists() and not _media.is_pdf(rp):
                print(f"  Warning: {rp.name} is not a PDF; not embedded.",
                      file=sys.stderr)
                continue
            uniq.append(rp)

    if link_pdfs:
        for p in uniq:
            out[str(p)] = _relative_link(p, output_path)
        return out

    def size_of(p: Path) -> int:
        try:
            return p.stat().st_size
        except OSError:
            return 0

    if asset_budget is not None:
        uniq.sort(key=size_of)

    pdf_dir = output_path.parent / (output_path.stem + "_pdfs")
    taken: set[str] = set()
    by_hash: dict[str, str] = {}
    spent = deduped = 0
    linked: list[tuple[str, int]] = []
    for p in uniq:
        try:
            data = p.read_bytes()
        except OSError as e:
            print(f"  Warning: could not read {p}: {e}", file=sys.stderr)
            continue
        digest = hashlib.sha256(data).hexdigest()
        if digest in by_hash:
            out[str(p)] = by_hash[digest]
            deduped += 1
            continue
        if asset_budget is not None and spent + len(data) > asset_budget:
            out[str(p)] = by_hash[digest] = _relative_link(p, output_path)
            linked.append((p.name, len(data)))
            continue
        pdf_dir.mkdir(exist_ok=True)
        viewer_file = pdf_dir / (_viewer_name(p, taken) + ".html")
        viewer_file.write_text(
            _pdfjs_viewer_template().replace(
                "__PDF_BASE64__", base64.b64encode(data).decode("ascii")),
            encoding="utf-8")
        out[str(p)] = by_hash[digest] = viewer_file.relative_to(
            output_path.parent).as_posix()
        spent += len(data)
    if deduped or linked:
        embedded = len(by_hash) - len(linked)
        print(f"  Asset pool: {embedded} embedded ({spent / 1e6:.1f} MB)"
              + (f", {deduped} duplicate path(s) share a viewer"
                 if deduped else "")
              + (f", {len(linked)} linked instead of embedded "
                 f"(--asset-budget {asset_budget:,} bytes)" if linked else ""),
              file=sys.stderr)
        for name, nbytes in linked:
            print(f"    linked (not embedded): {name} ({nbytes / 1e6:.1f} MB)",
                  file=sys.stderr)
    return out


def _source_href(src: dict, viewers: dict[str, str],
                 link_pdfs: bool) -> str | None:
    """The viewer URL, with its landing hash, for one resolved source ref."""
    resolved = src.get("_resolved_path")
    base_url = viewers.get(resolved) if resolved else None
    if not base_url:
        return None
    if src.get("_kind") in ("transcript", "media"):
        return base_url + _media.av_source_hash(src)
    if link_pdfs:
        page = src.get("page")
        return base_url + (f"#page={page}"
                           if isinstance(page, int) and page > 0 else "")
    return base_url + _fact_source_hash(src)


def _fact_source_hash(src: dict) -> str:
    """Build the viewer hash fragment for a fact source ref."""
    parts = []
    page = src.get("page")
    if isinstance(page, int) and page > 0:
        parts.append(f"page={page}")
    qt = (src.get("quote") or "").strip()
    para_pin = (src.get("para_pin") or "").strip()
    if qt:
        parts.append("hl=" + quote(qt[:200]))
    elif para_pin:
        m = re.search(r"\d+", para_pin)
        if m:
            # Candidate forms tried in order — court PDFs number paragraphs
            # as "¶ 9", "¶9", "[¶9]", or plain "9." depending on the drafter.
            n = m.group(0)
            parts.append("search=" + quote(f"¶ {n}||¶{n}||[¶{n}]||{n}."))
    return ("#" + "&".join(parts)) if parts else ""

_CSS = """\
:root {
  --bg: #1a1a2e;
  --surface: #222244;
  --surface-alt: #2a2a4a;
  --border: #3a3a5c;
  --text: #e0e0e8;
  --text-muted: #8888aa;
  --accent: #5b8def;
  --accent-dim: #3a5a9a;
  --verified: #4a9;
  --flagged: #d68;
  --skipped: #888;
  --highlight: #5b8def22;
  --cite-hl: #e8b93166;
  --cite-hl-border: #d4a017;
}
* { margin:0; padding:0; box-sizing:border-box; }
body {
  font-family: 'SF Mono','Cascadia Code','JetBrains Mono',monospace;
  background: var(--bg); color: var(--text);
  height: 100vh; display: flex; flex-direction: column; overflow: hidden;
}
header {
  display:flex; align-items:center; justify-content:space-between;
  padding:10px 20px; background:var(--surface);
  border-bottom:1px solid var(--border); flex-shrink:0;
}
header h1 { font-size:14px; font-weight:600; }
.header-meta {
  display:flex; align-items:center; gap:20px;
  font-size:12px; color:var(--text-muted);
}
.progress-bar {
  width:120px; height:6px; background:var(--border);
  border-radius:3px; overflow:hidden;
}
.progress-fill {
  height:100%; width:0%; background:var(--accent);
  border-radius:3px; transition:width 0.3s ease;
}
.counter {
  font-variant-numeric:tabular-nums; color:var(--accent); font-weight:600;
}
main { display:flex; flex:1; overflow:hidden; }

/* Sidebar */
.sidebar {
  width:280px; background:var(--surface);
  border-right:1px solid var(--border);
  display:flex; flex-direction:column; flex-shrink:0;
}
.sidebar-header {
  padding:12px 16px; font-size:11px; font-weight:600;
  text-transform:uppercase; letter-spacing:0.05em;
  color:var(--text-muted); border-bottom:1px solid var(--border);
}
/* Lane filter. Supplied authorities review alongside citations rather than
   in a section of their own; these chips isolate a lane on demand without
   splitting the navigation order. */
.lane-filter {
  display:flex; gap:4px; padding:8px 10px;
  border-bottom:1px solid var(--border); flex-wrap:wrap;
}
.lane-chip {
  font-size:10px; padding:3px 8px; border-radius:10px; cursor:pointer;
  border:1px solid var(--border); color:var(--text-muted);
  background:transparent; user-select:none; white-space:nowrap;
}
.lane-chip:hover { color:var(--text); border-color:var(--text-muted); }
.lane-chip.on {
  background:var(--accent); border-color:var(--accent); color:#fff;
  font-weight:600;
}
.lane-chip .n { opacity:0.75; margin-left:4px; font-variant-numeric:tabular-nums; }

.cite-list { flex:1; overflow-y:auto; padding:4px 0; }
.cite-item {
  padding:8px 16px; cursor:pointer;
  border-left:3px solid transparent;
  display:flex; align-items:center; gap:8px;
  font-size:12px; transition:background 0.15s;
}
.cite-item:hover { background:var(--surface-alt); }
.cite-item.active {
  background:var(--highlight);
  border-left-color:var(--accent);
}
.cite-item .dot {
  width:8px; height:8px; border-radius:50%;
  flex-shrink:0; background:var(--border);
}
.cite-item .dot.verified { background:var(--verified); }
.cite-item .dot.flagged { background:var(--flagged); }
.cite-item .dot.skipped { background:var(--skipped); }
.cite-item .lbl {
  flex:1; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
.cite-item .typ {
  font-size:10px; color:var(--text-muted); flex-shrink:0;
}
.cite-item .via {
  font-size:9px; flex-shrink:0; padding:1px 5px; border-radius:3px;
  border:1px solid var(--border); color:var(--text-muted);
  text-transform:lowercase; letter-spacing:.02em;
}
/* MCP/local tiers are authoritative; web is the weaker fallback. Distinguished
   by border weight + label text (not color alone) for colorblind safety. */
.cite-item .via.mcp, .cite-group-hdr .via.mcp { border-color:var(--text-muted); font-weight:600; }
.cite-item .via.web, .cite-group-hdr .via.web { border-style:dashed; }

/* Authority group headers: one per cited case; occurrences nest below */
.cite-group-hdr {
  display:flex; align-items:baseline; gap:6px; cursor:pointer;
  padding:9px 12px 5px; margin-top:6px;
  border-top:1px solid var(--border);
  font-size:11px;
}
.cite-group-hdr:first-child { border-top:none; margin-top:0; }
.cite-group-hdr:hover { background:var(--surface-alt); }
/* The name keeps a floor and the cite gives way first. Every badge beside
   them is flex-shrink:0, so a name allowed to shrink to nothing did exactly
   that whenever a "parallels ok" badge took the room. */
.cite-group-hdr .gname {
  font-weight:600; color:var(--text);
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
  flex:0 1 auto; min-width:7ch;
}
.cite-group-hdr .gcite {
  color:var(--text-muted); flex:0 4 auto; min-width:4ch;
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
  max-width:40%;
}
.cite-group-hdr .via {
  font-size:9px; flex-shrink:0; padding:1px 5px; border-radius:3px;
  border:1px solid var(--border); color:var(--text-muted);
  text-transform:lowercase; letter-spacing:.02em;
}
/* Parallel-cite verdict. Blue/amber/slate, never red-green: the three
   states must stay distinguishable to a red-green colorblind reviewer, and
   each carries a distinct word and border weight as well as a hue. */
.cite-group-hdr .pbadge {
  font-size:9px; flex-shrink:0; padding:1px 5px; border-radius:3px;
  border:1px solid var(--border); color:var(--text-muted);
  text-transform:lowercase; letter-spacing:.02em; cursor:help;
}
.cite-group-hdr .pbadge.p-consistent {
  color:#1a6f6f; background:#dcecec; border-color:#7fb5b5;
}
.cite-group-hdr .pbadge.p-mismatch {
  color:#8a2f3b; background:#f6dee1; border-color:#c98793;
  border-width:2px; font-weight:600;
}
.cite-group-hdr .pbadge.p-not_found {
  color:#8a6d1a; background:#f5edd2; border-color:#e3d49a;
  border-width:2px; font-weight:600;
}
.cite-group-hdr .pbadge.p-unverified {
  color:#5a6472; background:#e6e9ed; border-color:#aab2bd;
  border-style:dashed;
}
/* Confirmation for a save or copy. The page cannot write to the case
   folder itself, so the reviewer needs to be told what to do with the file
   and that something happened at all. */
.save-status {
  font-size:11px; color:var(--accent); margin-left:10px;
  opacity:0; transition:opacity .2s; pointer-events:none;
  max-width:46ch; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
}
.save-status.show { opacity:1; }
@media (prefers-reduced-motion: reduce) {
  .save-status { transition:none; }
}
.cite-group-hdr .glink {
  flex-shrink:0; color:var(--accent); text-decoration:none; font-size:12px;
}
.cite-group-hdr .gcount {
  margin-left:auto; flex-shrink:0;
  font-size:9px; color:var(--text-muted);
  border:1px solid var(--border); border-radius:8px; padding:0 6px;
}
.cite-item { padding-left:26px; }
.cite-item .ploc {
  font-size:10px; color:var(--text-muted); flex-shrink:0;
}
.cite-item .pin-warn { color:var(--flagged); }

/* Content */
.content { flex:1; display:flex; flex-direction:column; overflow:hidden; }
.split { flex:1; display:flex; flex-direction:column; overflow:hidden; }

/* Draft pane */
.pane-draft {
  flex:0 0 40%; display:flex; flex-direction:column;
  overflow:hidden; min-height:120px;
}
.pane-hdr {
  padding:8px 20px; background:var(--surface);
  border-bottom:1px solid var(--border);
  display:flex; align-items:center; justify-content:space-between;
  flex-shrink:0;
}
.pane-hdr .ptitle {
  font-size:11px; font-weight:600; text-transform:uppercase;
  letter-spacing:0.05em; color:var(--text-muted);
}
.pane-hdr .ctitle { font-size:13px; font-weight:600; color:var(--text); }
.pane-hdr .curl {
  font-size:11px; color:var(--accent); text-decoration:none;
  max-width:50%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
}
.pane-hdr .curl:hover { text-decoration:underline; }
/* The cited case's short name, centered between the view switcher and the
   URL, so an Id. row says which case it is. The URL gives up width first. */
.pane-src .pane-hdr .curl { flex:0 4 auto; min-width:8ch; }
.pane-src .pane-hdr .src-mode-wrap { flex-shrink:0; }
.src-name {
  flex:1 1 auto; min-width:6ch; padding:0 16px; text-align:center;
  font-family:'Charter','Georgia',serif; font-style:italic; font-size:14px;
  color:var(--text);
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}

.draft-body {
  flex:1; padding:16px 24px; overflow-y:auto;
  line-height:1.7; font-family:'Charter','Georgia',serif; font-size:15px;
}
.opinion-header {
  margin-bottom:20px; padding:12px 16px;
  text-align:center; font-style:italic;
  color:var(--text-muted); white-space:pre-line;
  border-bottom:1px solid var(--border);
}
.opinion-para {
  padding:8px 16px; margin:2px 0;
  border-left:3px solid transparent;
  border-radius:4px;
  transition:background 0.2s, border-color 0.2s;
}
.opinion-para.active-para {
  background:var(--highlight);
  border-left-color:var(--accent);
}
.para-marker {
  color:var(--accent); font-weight:600;
  font-family:'SF Mono','Cascadia Code',monospace; font-size:12px;
}
.opinion-heading {
  text-align:center; font-weight:600;
  margin:14px 0 4px; padding:0 16px;
}
.opinion-heading.level-2 { margin-top:10px; }
.opinion-heading.level-3 { margin-top:8px; font-weight:500; font-style:italic; }
.opinion-quote {
  margin:10px 32px; padding:0;
  font-size:14px;
}
.draft-link {
  color:var(--text); text-decoration:none;
  border-bottom:1px dotted var(--text-muted);
}
.draft-link:hover { color:var(--accent); border-bottom-color:var(--accent); }
/* Horizontal padding is deliberately 0. This span is inline, so left/right
   padding occupies real layout space and shoves the surrounding words apart
   for as long as the highlight is mounted — the text visibly springs back
   when navigation moves the highlight elsewhere. Worse, highlightQuoteInPara
   wraps one span per text node, so a case name straddling an <em> boundary
   got the same false gap in its middle. Vertical padding is safe: on an
   inline box it grows the painted background without affecting line layout.
   To restore visual breathing room, use box-shadow spread (painted outside
   the border box, zero layout cost), never padding. */
.cite-hl {
  background:var(--cite-hl); padding:2px 0;
  border-radius:3px; border-bottom:2px solid var(--cite-hl-border);
  animation: cite-flash 0.6s ease-out;
}
/* A citation with several pinpoints: the whole list is marked lightly, and
   .cite-hl falls on the one pinpoint the source pane is showing. */
.cite-ctx { border-bottom:2px dashed var(--cite-hl-border); padding:2px 0; }
.src-hl {
  background:#ffe08a; color:#1a1a1a; border-bottom:2px solid #8a6100;
  border-radius:2px;
}
.cite-ctx .cite-hl { font-weight:700; padding:2px 3px; }
@keyframes cite-flash {
  0% { background:#e8b93100; }
  30% { background:#e8b931aa; }
  100% { background:var(--cite-hl); }
}

/* Resize handles */
.resize-handle {
  height:5px; background:var(--accent-dim); cursor:row-resize;
  flex-shrink:0; position:relative;
}
.resize-handle::after {
  content:''; position:absolute; left:50%; top:50%;
  transform:translate(-50%,-50%);
  width:32px; height:2px; background:var(--accent); border-radius:1px;
}

/* Sidebar splitter. Sits between the citation list and the content pane;
   drag to resize, double-click to restore the default width. */
.sidebar-resize {
  width:5px; background:var(--border); cursor:col-resize;
  flex-shrink:0; position:relative; transition:background 0.15s;
}
.sidebar-resize:hover, .sidebar-resize.dragging { background:var(--accent-dim); }
.sidebar-resize::after {
  content:''; position:absolute; left:50%; top:50%;
  transform:translate(-50%,-50%);
  width:2px; height:32px; background:var(--accent); border-radius:1px;
  opacity:0; transition:opacity 0.15s;
}
.sidebar-resize:hover::after, .sidebar-resize.dragging::after { opacity:1; }

/* While a drag is in flight, iframes must stop swallowing mousemove — the
   source pane hosts PDF viewers, and without this the drag freezes the
   instant the pointer crosses one. Selection is suppressed for the same
   reason a text drag would otherwise start. */
body.resizing { user-select:none; -webkit-user-select:none; }
body.resizing iframe { pointer-events:none; }

/* Source pane */
.pane-src {
  flex:1; display:flex; flex-direction:column; overflow:hidden;
  min-height:120px;
}
.pane-src iframe {
  flex:1; border:none; background:#fff; width:100%;
}
/* ndlaw is a compiled copy, not an official source — say so in the pane,
   not only in a footer the reviewer scrolls past. Amber, and paired with the
   word "unofficial", so it reads the same to a red-green colorblind viewer. */
.unofficial-badge, .official-badge {
  margin-left:auto; flex:none;
  font-family:'SF Mono',monospace; font-size:10px; letter-spacing:.04em;
  text-transform:uppercase; cursor:help;
  border-radius:3px; padding:2px 6px;
}
.unofficial-badge {
  color:#8a6d1a; background:#f5edd2; border:1px solid #e3d49a;
}
/* Blue against the amber above — distinguishable without relying on a
   red/green contrast, and the words differ regardless of color. */
.official-badge {
  color:#1a4d8a; background:#dde8f5; border:1px solid #9ab8dc;
}
.pane-src .no-url, .pane-src .no-local {
  flex:1; display:flex; flex-direction:column;
  align-items:center; justify-content:center;
  color:var(--text-muted); font-size:13px; gap:16px;
}
.passage-box {
  flex:1; overflow-y:auto; padding:20px 28px;
  font-family: Georgia, 'Times New Roman', serif;
  font-size:15px; line-height:1.7;
  background:#fdfcf8; color:#222;
}
.passage-box .passage-caption {
  font-family:'SF Mono',monospace; font-size:11px;
  color:#8a6d1a; background:#f5edd2; border:1px solid #e3d49a;
  border-radius:4px; padding:6px 10px; margin-bottom:14px;
}
.pin-missing {
  font-family:'SF Mono',monospace; font-size:12px; font-weight:600;
  color:#5c4400; background:#f5edd2; border:2px dashed #b8860b;
  border-radius:4px; padding:8px 12px; margin:8px;
}
.passage-box blockquote {
  margin:0; padding-left:14px; border-left:3px solid #d4a017;
  white-space:pre-wrap;
}
.open-tab-btn {
  display:inline-block; padding:10px 20px;
  font-size:13px; color:#fff; background:var(--accent);
  border-radius:6px; text-decoration:none;
  font-family:'SF Mono',monospace; font-weight:600;
  transition:background 0.15s;
}
.open-tab-btn:hover { background:var(--accent-dim); }
.fallback-link {
  position:absolute; bottom:8px; right:12px;
  font-size:11px; color:var(--accent); background:var(--surface);
  padding:4px 10px; border-radius:4px;
  border:1px solid var(--border); text-decoration:none;
  font-family:'SF Mono',monospace; z-index:10;
}
.fallback-link:hover { background:var(--accent-dim); color:#fff; }
/* The source pane's header label IS the view switcher: it names the view you
   are looking at and cycles on click, with that view's own URL to its right.
   Chips floating over the body could not do this — they had to name the view
   you were NOT in, and they overlapped the PDF viewer's own controls. */
.src-mode-wrap { display:flex; align-items:center; gap:8px; min-width:0; }
.src-mode {
  font:inherit; font-size:11px; font-weight:600; text-transform:uppercase;
  letter-spacing:0.05em; color:var(--text-muted);
  background:none; border:1px solid transparent; border-radius:4px;
  padding:3px 8px; margin:-3px -8px;
}
.src-mode.cycles { cursor:pointer; }
.src-mode.cycles:hover {
  color:var(--text); border-color:var(--border); background:var(--bg);
}
.src-mode.cycles::after { content:' \\21bb'; opacity:.55; }
/* ndlaw.org is a domain, not a label — show it as written, per its own
   spelling, rather than shouting it in caps like the other two states.
   is-domain does the same for the web-source modes whose labels are
   domains or citation forms (ndcourts.gov, U.S. Reports (LOC)). */
.src-mode.mode-ndlaw, .src-mode.is-domain { text-transform:none; letter-spacing:0; }
.src-badge {
  font-family:'SF Mono',monospace; font-size:10px; letter-spacing:.04em;
  text-transform:uppercase; cursor:help; flex:none;
  border-radius:3px; padding:2px 6px;
  color:#8a6d1a; background:#f5edd2; border:1px solid #e3d49a;
}
.src-badge.is-official { color:#1a4d8a; background:#dde8f5; border-color:#9ab8dc; }
.src-badge.is-offline  { color:#4a4a4a; background:#e8e8e6; border-color:#c9c9c5; }
.local-ref-html {
  flex:1; overflow-y:auto; padding:24px 36px;
  font-family:'Charter','Georgia','Times New Roman',serif; font-size:17px;
  line-height:1.85; color:#1a1a1a; background:#fdfdf8;
  margin:0;
}
.src-meta-card {
  font-family:system-ui,sans-serif;
  background:#f2f1e8; border:1px solid #ddd9c4; border-radius:6px;
  padding:12px 16px; margin-bottom:20px;
}
.src-meta-card .src-meta-title {
  font-size:16px; font-weight:650; color:#1a1a2e; margin-bottom:2px;
}
.src-meta-card .src-meta-line {
  font-size:12px; color:#555; line-height:1.6;
}
.local-ref-html h1, .local-ref-html h2, .local-ref-html h3, .local-ref-html h4 {
  color:#1a1a2e; margin:1.4em 0 0.5em; font-family:system-ui,sans-serif;
}
.local-ref-html h1 { font-size:22px; }
.local-ref-html h2 { font-size:19px; }
.local-ref-html h3 { font-size:17px; }
.local-ref-html p { margin:0.7em 0; }
.local-ref-html blockquote {
  border-left:3px solid #b0b0c0; margin:1em 0; padding:6px 20px;
  color:#333; background:#f4f4f0; font-size:16px;
}
.local-ref-html .para-anchor {
  font-weight:700; color:#2255aa; scroll-margin-top:40px;
}
.local-ref-html .sec-anchor {
  font-weight:600; color:#2255aa; scroll-margin-top:40px;
}
.local-ref-html .star-anchor {
  font-weight:700; color:#8a6d1a; scroll-margin-top:40px;
}
.local-ref-html .pinpoint-active {
  background:#fde68a; padding:3px 8px; border-radius:4px;
  outline:2px solid #d4a017; outline-offset:3px;
  animation: pinpoint-pulse 1.5s ease-in-out;
}
@keyframes pinpoint-pulse {
  0% { outline-color:#d4a017; outline-offset:3px; }
  50% { outline-color:#e8c840; outline-offset:6px; }
  100% { outline-color:#d4a017; outline-offset:3px; }
}
.search-hint {
  position:absolute; bottom:8px; left:12px;
  font-size:11px; color:var(--text-muted); background:var(--surface);
  padding:4px 10px; border-radius:4px;
  border:1px solid var(--border);
  font-family:'SF Mono',monospace; z-index:10;
}
.search-hint code { color:var(--accent); }

/* Action bar */
.action-bar {
  padding:10px 20px; background:var(--surface);
  border-top:1px solid var(--border);
  display:flex; align-items:center; gap:16px;
  flex-shrink:0;
}
.actions { display:flex; gap:8px; }
.btn {
  padding:6px 14px; border:1px solid var(--border); border-radius:4px;
  background:var(--surface-alt); color:var(--text);
  font-family:inherit; font-size:12px; cursor:pointer;
  transition:all 0.15s; display:flex; align-items:center; gap:6px;
}
.btn:hover { border-color:var(--accent); }
.btn.v-btn.active { background:#4a92; border-color:var(--verified); color:var(--verified); }
.btn.f-btn.active { background:#d682; border-color:var(--flagged); color:var(--flagged); }
.btn.s-btn.active { background:#8882; border-color:var(--skipped); color:var(--skipped); }
.notes-input {
  flex:1; padding:6px 12px; background:var(--bg);
  border:1px solid var(--border); border-radius:4px;
  color:var(--text); font-family:inherit; font-size:12px;
  min-width:0;
}
.notes-input::placeholder { color:var(--text-muted); }
.notes-input:focus { outline:none; border-color:var(--accent); }
.kbd {
  display:inline-block; padding:1px 5px; font-size:10px;
  background:var(--bg); border:1px solid var(--border);
  border-radius:3px; color:var(--text-muted); font-family:inherit;
}
.shortcuts {
  display:flex; gap:14px; font-size:11px; color:var(--text-muted);
  flex-shrink:0;
}
.shortcuts span { display:flex; align-items:center; gap:4px; }
#auto-advance-indicator {
  font-size:10px; padding:2px 8px; border-radius:3px;
  background:var(--accent-dim); color:var(--text); font-weight:600;
}

/* Help modal */
.help-overlay {
  display:none; position:fixed; inset:0; background:#000a;
  z-index:100; align-items:center; justify-content:center;
}
.help-overlay.visible { display:flex; }
.help-box {
  background:var(--surface); border:1px solid var(--border);
  border-radius:8px; padding:24px 32px; max-width:420px;
  font-size:13px; line-height:1.8;
}
.help-box h2 { font-size:15px; margin-bottom:12px; }
.help-box .row { display:flex; gap:12px; }
.help-box .row .k { width:80px; text-align:right; color:var(--accent); }

/* Factual-assertion entries (Pass 4 ledger) */
.typ.fact-verified { color:var(--verified); }
.typ.fact-discrepancy { color:var(--flagged); font-weight:700; }
.typ.fact-unverified { color:var(--text-muted); }
.fact-hdr .gname { color:var(--accent); }
.fact-banner {
  flex-shrink:0; padding:8px 14px; font-size:12px; line-height:1.5;
  background:var(--surface-alt); border-bottom:1px solid var(--border);
  max-height:110px; overflow-y:auto;
}
.fact-banner.discrepancy { border-left:3px solid var(--flagged); }
.fact-banner.verified { border-left:3px solid var(--verified); }
.fact-banner.unverified { border-left:3px solid var(--skipped); }
/* Composite facts: evidence table beside the PDF. Amber marks a caution and
   is always paired with a glyph or a word, never colour alone. */
.fact-banner.clamp { max-height:3.6em; overflow:hidden; cursor:pointer; }
.fact-warn {
  flex-shrink:0; padding:6px 14px; font-size:12px; line-height:1.4;
  background:#4a3a12; color:#ffd98a; border-left:3px solid #e8b931;
  border-bottom:1px solid var(--border);
}
.ev-split { flex:1; display:flex; min-height:0; }
.ev-left { display:flex; flex-direction:column; min-width:240px; overflow:auto; }
.ev-left .fact-banner:not(.clamp) { max-height:none; overflow:visible; cursor:pointer; }
.ev-drag { width:6px; flex-shrink:0; cursor:col-resize; background:var(--border); }
.ev-drag:hover { background:var(--accent-dim); }
.ev-right { flex:1; min-width:0; display:flex; flex-direction:column; }
.ev-head { flex-shrink:0; padding:8px 10px 4px; font-size:12px; }
.ev-table { border-collapse:collapse; width:100%; font-size:12px; table-layout:fixed; }
.ev-table th:first-child { width:26px; }
.ev-table th:nth-child(2) { width:108px; max-width:42%; text-transform:capitalize; }
.ev-table th {
  text-align:left; padding:4px 8px; font-weight:600; color:var(--text-muted);
  position:sticky; top:0; background:var(--surface);
}
.ev-table td { padding:5px 8px; border:1px solid var(--border); vertical-align:top; }
.ev-table td, .ev-table th { overflow-wrap:anywhere; }
.ev-cell { cursor:pointer; }
.ev-cell:hover { background:var(--highlight); }
.ev-cell.on { background:var(--accent-dim); outline:2px solid var(--accent); outline-offset:-2px; }
.ev-cell.empty { cursor:default; color:var(--text-muted); }
.ev-val { font-weight:600; }
.ev-pin { color:var(--text-muted); font-size:11px; }
.ev-q {
  font-style:italic; font-size:11px; margin-top:2px;
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
.ev-cell.on .ev-pin { color:var(--text); }
.ev-inf {
  display:inline-block; white-space:nowrap;
  font-size:10px; font-weight:400; margin-left:4px; padding:0 4px;
  border:1px dashed #e8b931; border-radius:3px; color:#ffd98a;
}
.ev-comp { flex-shrink:0; padding:6px 10px; font-size:12px; border-top:1px solid var(--border); }
.ev-comp.on { background:var(--accent-dim); }
.ev-comp[data-src] { cursor:pointer; }
.ev-count { font-size:10px; color:var(--text-muted); margin-right:4px; }
.typ.fact-warned { color:#ffd98a; margin-right:3px; }

::-webkit-scrollbar { width:6px; }
::-webkit-scrollbar-track { background:transparent; }
::-webkit-scrollbar-thumb { background:var(--border); border-radius:3px; }
::-webkit-scrollbar-thumb:hover { background:var(--text-muted); }
"""

_JS = """\
(function() {
  const DATA = __DATA__;
  const SOURCES = __SOURCES__;
  const STORAGE_KEY = 'cite-review-' + __FILE_KEY__;
  const LAYOUT_KEY = 'cite-review-layout-' + __FILE_KEY__;
  const META = __META__;
  // Marks carried over from a previous review, already re-keyed to this
  // build's offsets by review_state.py. Empty unless --resume-state was used.
  const RESUME = __RESUME__;

  let currentIdx = 0;
  let autoAdvance = true;
  let state = loadState();
  const resumed = applyResume();

  // Additive merge: a restored mark fills an entry this browser has not
  // touched, and never overwrites work done here. Silent restoration would
  // be indistinguishable from work the reviewer did themselves, so it is
  // announced.
  function applyResume() {
    let n = 0;
    for (const k in RESUME) {
      if (!Object.prototype.hasOwnProperty.call(RESUME, k)) continue;
      const cur = state[k];
      if (cur && (cur.status || cur.notes)) continue;
      state[k] = { status: RESUME[k].status || null,
                   notes: RESUME[k].notes || '' };
      n++;
    }
    if (n) saveState();
    return n;
  }

  function loadState() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) return JSON.parse(raw);
    } catch(e) {}
    return {};
  }

  function saveState() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(state)); } catch(e) {}
  }

  // Review state is keyed by character position (stable across page
  // regenerations); index is the fallback for entries without one. Fact
  // entries get their own prefix so a fact anchored at the same offset as a
  // citation never shares its status.
  function stateKey(idx) {
    const d = DATA[idx];
    const pre = (d && d.kind === 'fact') ? 'f' : '';
    return (d && d.position != null) ? pre + 'p' + d.position
                                     : pre + 'i' + idx;
  }

  function getCiteState(idx) {
    return state[stateKey(idx)] || { status: null, notes: '' };
  }

  function setCiteState(idx, key, val) {
    const k = stateKey(idx);
    if (!state[k]) state[k] = { status: null, notes: '' };
    state[k][key] = val;
    saveState();
  }

  function citeItemEl(idx) {
    return document.querySelector('.cite-item[data-idx="' + idx + '"]');
  }

  // Parallel-cite verdicts. 'consistent' earns the collapse to a single
  // lead-reporter row; 'mismatch' and 'not_found' keep every member visible
  // because the draft's pairing is contradicted or unlocatable.
  const PBADGE = {
    consistent: 'parallels ok',
    mismatch:   'parallel mismatch',
    not_found:  'parallel not located',
    unverified: 'parallels unchecked'
  };

  // Render sidebar grouped by authority: one header per cited case/
  // authority, one row per occurrence (full cite, repeat, short form, Id.)
  const listEl = document.querySelector('.cite-list');
  const groups = [];
  const groupByKey = {};
  DATA.forEach((d, i) => {
    if (d.kind === 'fact') return;  // facts render in their own section below
    // Supplied authorities group here alongside citations by design: the
    // review question is the same one, so they share the loop, the grouping,
    // and the keybindings. The `supplied` via badge is what distinguishes
    // them, plus the filter chips.
    const key = d.authority || d.normalized || d.cite_text;
    let g = groupByKey[key];
    if (!g) {
      g = { key: key, items: [], name: null, url: null, via: null,
            parallel: null, pstatus: null, pdetail: null };
      groupByKey[key] = g;
      groups.push(g);
    }
    // Short name first ("Bice"), full caption on hover; a caption-less
    // authority falls back as before.
    if (!g.name && d.short_name) { g.name = d.short_name; g.full = d.full_name; }
    if (!g.name && d.case_name) g.name = d.case_name;
    if (!g.name && d.antecedent_name) g.name = d.antecedent_name;
    if (!g.url && d.url) g.url = d.url;
    if (!g.via && d.via) g.via = d.via;
    if (!g.parallel && d.parallel_cite && !d.is_repeat) g.parallel = d.parallel_cite;
    // Parallel-cite verdict is an authority-level fact; take it from any
    // occurrence that carries one. A flagged group keeps every member as its
    // own row, so the badge must appear on the group header above them all.
    if (!g.pstatus && d.parallel_status) {
      g.pstatus = d.parallel_status; g.pdetail = d.parallel_detail || '';
    }
    g.items.push(i);
  });

  groups.forEach(g => {
    const hdr = document.createElement('div');
    hdr.className = 'cite-group-hdr';
    const viaCls = g.via === 'web' ? ' web'
      : (g.via === 'ndlaw' || g.via === 'CourtListener' || g.via === 'ndcourts-mcp') ? ' mcp' : '';  // 'ndcourts-mcp': legacy via label
    hdr.innerHTML =
      '<span class="gname"' + (g.full ? ' title="' + esc(g.full) + '"' : '') + '>' +
        escWithItalics(g.name || g.key) + '</span>' +
      (g.name ? '<span class="gcite">' + esc(g.key) +
        (g.parallel ? ', ' + esc(g.parallel) : '') + '</span>' : '') +
      (g.via ? '<span class="via' + viaCls + '" title="Verified via ' + esc(g.via) + '">' + esc(g.via) + '</span>' : '') +
      (g.pstatus ? '<span class="pbadge p-' + esc(g.pstatus) + '" title="' +
        esc(g.pdetail || '') + '">' + esc(PBADGE[g.pstatus] || g.pstatus) + '</span>' : '') +
      (g.url ? '<a class="glink" href="' + esc(g.url) + '" target="_blank" title="' + esc(g.url) + '">&#x2197;</a>' : '') +
      '<span class="gcount">' + g.items.length + '</span>';
    var glink = hdr.querySelector('.glink');
    if (glink) glink.addEventListener('click', function(e) { e.stopPropagation(); });
    hdr.addEventListener('click', () => navigate(g.items[0]));
    listEl.appendChild(hdr);

    g.items.forEach(i => {
      const d = DATA[i];
      const item = document.createElement('div');
      item.className = 'cite-item' + (i === 0 ? ' active' : '');
      item.dataset.idx = i;
      const cs = getCiteState(i);
      item.innerHTML =
        '<div class="dot' + (cs.status ? ' ' + cs.status : '') + '"></div>' +
        // A pinpoint of a list leads with the pinpoint: the rows share the
        // rest, and a narrow sidebar cuts the end off.
        '<span class="lbl">' + (d.pin_list
          ? '<b>' + esc(d.pin_list.label) + '</b> · ' + escWithItalics(d.pin_list.text)
          : escWithItalics(d.cite_text)) +
        (d.pin_warning ? ' <span class="pin-warn" title="' + esc(d.pin_warning) + '">&#x26a0;</span>' : '') +
        '</span>' +
        (d.para_num != null ? '<span class="ploc">&#xb6;' + d.para_num + '</span>' : '') +
        '<span class="typ">' + esc(d.pin_list ? d.pin_list.n + ' of ' + d.pin_list.of
          : d.is_repeat ? 'repeat' : d.cite_type) + '</span>';
      if (d.antecedent_name) item.title = 'Case name in draft: ' + d.antecedent_name;
      item.addEventListener('click', () => navigate(i));
      listEl.appendChild(item);
    });
  });

  // Factual assertions section (Pass 4 ledger entries, kind === 'fact')
  const factIdxs = [];
  DATA.forEach((d, i) => { if (d.kind === 'fact') factIdxs.push(i); });
  if (factIdxs.length) {
    const hdr = document.createElement('div');
    hdr.className = 'cite-group-hdr fact-hdr';
    hdr.innerHTML =
      '<span class="gname">Factual assertions</span>' +
      '<span class="gcount">' + factIdxs.length + '</span>';
    hdr.addEventListener('click', () => navigate(factIdxs[0]));
    listEl.appendChild(hdr);
    factIdxs.forEach(i => {
      const d = DATA[i];
      const item = document.createElement('div');
      item.className = 'cite-item fact';
      item.dataset.idx = i;
      const cs = getCiteState(i);
      item.innerHTML =
        '<div class="dot' + (cs.status ? ' ' + cs.status : '') + '"></div>' +
        '<span class="lbl">' + esc(d.claim) + '</span>' +
        (d.para_num != null ? '<span class="ploc">&#xb6;' + d.para_num + '</span>' : '') +
        (d.evidence ? '<span class="ev-count" title="Evidence rows' +
          (d.evidence.expected ? ' of the number the claim counts' : '') + '">' +
          d.evidence.rows.length +
          (d.evidence.expected ? '/' + d.evidence.expected : '') + '</span>' : '') +
        (d.support_warning ? '<span class="typ fact-warned" title="Under-supported: ' +
          esc(d.support_warning) + '">&#9888;</span>' : '') +
        '<span class="typ fact-' + d.result + '" title="' +
          esc(d.result_label) + '">' + esc(d.result) +
          (d.support === 'sampled' ? ' &#9680;' : d.support === 'absence' ? ' &#8709;' : '') +
          '</span>';
      item.title = d.claim + (d.note ? ' \\u2014 ' + d.note : '');
      item.addEventListener('click', () => navigate(i));
      listEl.appendChild(item);
    });
  }

  // Lane filter. Hides rows rather than rebuilding the list, so indexes,
  // review state, and j/k order are untouched — a filter that renumbered
  // entries would invalidate every note keyed to them.
  function laneOf(d) {
    return d.kind === 'fact' ? 'facts'
         : d.kind === 'authority' ? 'authorities'
         : 'citations';
  }
  (function buildLaneFilter() {
    const counts = { citations: 0, authorities: 0, facts: 0 };
    DATA.forEach(d => { counts[laneOf(d)]++; });
    const lanes = [['all', 'All', DATA.length]].concat(
      [['citations', 'Citations', counts.citations],
       ['authorities', 'Authorities', counts.authorities],
       ['facts', 'Facts', counts.facts]].filter(l => l[2] > 0));
    // With only one populated lane the chips are noise.
    if (lanes.length <= 2) return;
    const bar = document.querySelector('.lane-filter');
    let active = 'all';
    lanes.forEach(([key, label, n]) => {
      const chip = document.createElement('div');
      chip.className = 'lane-chip' + (key === 'all' ? ' on' : '');
      chip.dataset.lane = key;
      chip.innerHTML = esc(label) + '<span class="n">' + n + '</span>';
      chip.addEventListener('click', () => {
        active = key;
        bar.querySelectorAll('.lane-chip').forEach(c =>
          c.classList.toggle('on', c.dataset.lane === active));
        applyLane(active);
      });
      bar.appendChild(chip);
    });
    function applyLane(lane) {
      document.querySelectorAll('.cite-item').forEach(el => {
        const d = DATA[+el.dataset.idx];
        el.style.display = (lane === 'all' || laneOf(d) === lane) ? '' : 'none';
      });
      // A group header survives only if it still has a visible row under it.
      let hdr = null, shown = 0;
      Array.from(document.querySelector('.cite-list').children).forEach(el => {
        if (el.classList.contains('cite-group-hdr')) {
          if (hdr) hdr.style.display = shown ? '' : 'none';
          hdr = el; shown = 0;
        } else if (el.style.display !== 'none') { shown++; }
      });
      if (hdr) hdr.style.display = shown ? '' : 'none';
    }
  })();

  function esc(s) {
    if (!s) return '';
    const el = document.createElement('span');
    el.textContent = s;
    return el.innerHTML;
  }

  function escWithItalics(s) {
    // HTML-escape then convert *text* to <em>text</em>
    var h = esc(s);
    return h.replace(/\\*([^*]+)\\*/g, '<em>$1</em>');
  }

  // Store original paragraph HTML for restoring after highlight removal
  const paraOriginals = {};
  document.querySelectorAll('.opinion-para').forEach(el => {
    paraOriginals[el.id] = el.innerHTML;
  });

  // Fold curly quotes and nbsp so a fact ledger quote matches the draft
  // regardless of which form each side carries (length-preserving).
  function foldQ(s) {
    return s.replace(/[\\u2018\\u2019]/g, "'")
            .replace(/[\\u201C\\u201D]/g, '"')
            .replace(/\\u00a0/g, ' ');
  }

  // Highlight a verbatim quote inside a rendered paragraph by walking its
  // text nodes — entity- and inline-markup-proof, unlike an HTML splice
  // (case names render inside <em> tags, so cite text spans inline markup).
  // occurrence selects the nth match; falls back to the first if absent.
  // Returns where the text starts in the paragraph, or -1.
  function highlightQuoteInPara(paraEl, quoteText, occurrence, cls) {
    if (!quoteText) return -1;
    const hay = foldQ(textNodesOf(paraEl).joined), needle = foldQ(quoteText);
    let at = -1, from = 0;
    for (let n = 0; n <= (occurrence || 0); n++) {
      at = hay.indexOf(needle, from);
      if (at === -1) break;
      from = at + needle.length;
    }
    if (at === -1) at = hay.indexOf(needle);
    if (at >= 0) wrapRange(paraEl, at, at + quoteText.length, cls || 'cite-hl');
    return at;
  }

  function textNodesOf(paraEl) {
    const walker = document.createTreeWalker(paraEl, NodeFilter.SHOW_TEXT);
    const nodes = [];
    let joined = '';
    while (walker.nextNode()) {
      nodes.push({ node: walker.currentNode, start: joined.length });
      joined += walker.currentNode.nodeValue;
    }
    return { nodes: nodes, joined: joined };
  }

  function wrapRange(paraEl, at, end, cls) {
    const nodes = textNodesOf(paraEl).nodes;
    for (let i = nodes.length - 1; i >= 0; i--) {
      const ns = nodes[i].start;
      const len = nodes[i].node.nodeValue.length;
      if (ns + len <= at || ns >= end) continue;
      const range = document.createRange();
      range.setStart(nodes[i].node, Math.max(at - ns, 0));
      range.setEnd(nodes[i].node, Math.min(end - ns, len));
      const span = document.createElement('span');
      span.className = cls;
      try { range.surroundContents(span); } catch (err) {}
    }
  }

  function navigate(idx, enterAtEnd) {
    if (idx < 0 || idx >= DATA.length) return;
    // Set by a composite fact so j/k walk its evidence cells before leaving.
    window._stepWithin = null;
    window._evCount = 0;
    // Save current notes
    const notesEl = document.getElementById('notes-input');
    if (notesEl) setCiteState(currentIdx, 'notes', notesEl.value);

    currentIdx = idx;
    const d = DATA[idx];
    const cs = getCiteState(idx);

    // Sidebar (items are grouped by authority, so select by data-idx,
    // not DOM order)
    document.querySelectorAll('.cite-item').forEach(el => {
      const isActive = Number(el.dataset.idx) === idx;
      el.classList.toggle('active', isActive);
      if (isActive) el.scrollIntoView({ block: 'nearest' });
    });

    // Draft pane header
    document.querySelector('.pane-hdr .ptitle').textContent =
      'Draft' + (d.para_num != null ? ' \\u2014 \\u00b6 ' + d.para_num : '');
    document.querySelector('.pane-hdr .ctitle').textContent = d.pin_list
      ? d.pin_list.text + ' — ' + d.pin_list.label +
        ' (' + d.pin_list.n + ' of ' + d.pin_list.of + ')'
      : d.cite_text;

    // Restore previous paragraph, highlight new one
    document.querySelectorAll('.opinion-para.active-para').forEach(el => {
      el.classList.remove('active-para');
      if (paraOriginals[el.id]) el.innerHTML = paraOriginals[el.id];
    });

    if (d.para_num != null) {
      const paraEl = document.getElementById('para-' + d.para_num);
      if (paraEl) {
        paraEl.classList.add('active-para');
        if (d.kind === 'fact') {
          // Fact entries highlight the verbatim draft quote via the text-node
          // walker: quotes routinely contain apostrophes (HTML-escaped in the
          // rendered markup) and can span inline citation links.
          highlightQuoteInPara(paraEl, d.draft_quote);
          paraEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
        } else {
          // Citation occurrences use the same markup-proof walker: the cite
          // text routinely spans <em> case names and draft links, which an
          // innerHTML splice cannot match. d.occurrence counts earlier
          // appearances of the same string in this paragraph (repeated short
          // cites, multiple Id.s).
          // One pinpoint of a list ("Id. ¶¶ 7, 12"): mark the list, then the
          // pinpoint the source pane is showing.
          const pl = d.pin_list;
          const at = pl ? highlightQuoteInPara(paraEl, pl.text, pl.occurrence, 'cite-ctx') : -1;
          if (at >= 0) wrapRange(paraEl, at + pl.start, at + pl.start + pl.length, 'cite-hl');
          else highlightQuoteInPara(paraEl, d.cite_text, d.occurrence || 0);
          paraEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      }
    }

    // Notes
    if (notesEl) notesEl.value = cs.notes || '';

    // Source pane
    const srcHdr = document.querySelector('.pane-src .pane-hdr');
    const urlLink = srcHdr.querySelector('.curl');
    const modeBtn = srcHdr.querySelector('.src-mode');
    const modeBadge = srcHdr.querySelector('.src-badge');
    const srcName = srcHdr.querySelector('.src-name');
    srcName.textContent = d.short_name || '';
    srcName.title = d.full_name || '';
    const srcBody = document.querySelector('.src-body');
    // How much a local copy is worth saying out loud. The text shows either
    // way; the badge is where a reviewer learns whether this file can stand
    // as verification. A copy fetched through a pairing THIS draft asserted
    // cannot confirm that pairing -- it is the draft's own claim, round-
    // tripped through a filename -- and a file with no provenance
    // sidecar says nothing about where it came from.
    function localBadge(d) {
      const t = d.source_trust || {};
      if (t.pairing_basis === 'asserted-by-source') return {
        badge: 'asserted pairing',
        title: 'Fetched under this reporter cite only because the draft paired '
             + 'it with another citation. Confirms the draft\\'s assertion, not '
             + 'the pairing — verify the parallel cite independently.'};
      if (t.origin === 'supplied') return {
        badge: 'supplied',
        title: 'Text from a copy supplied for this case'
             + (t.label ? ' (' + t.label + ')' : '') + '. Readable with no network.'};
      if (t.origin === 'ndlaw-corpus') return {
        badge: 'corpus',
        title: 'Text from the ndlaw corpus, which carries validation fixes '
             + 'the scraped copies do not. Readable with no network.'};
      if (t.origin === 'web-fetch') return {
        badge: 'fetched',
        title: 'Copy fetched from the web for this review' + (t.fetched ? ', ' + t.fetched.slice(0, 10) : '')
             + '. Readable with no network; may predate later corrections.'};
      return {
        badge: 'unverified copy',
        title: 'Local copy with no record of where it came from or '
             + 'when. Readable offline; not evidence of anything.'};
    }
    const sourceHtml = d.source_key ? SOURCES[d.source_key] : null;

    // ---- Source view modes -------------------------------------------------
    // Renderers write ONLY the content. The header carries the provenance
    // label and the URL for whichever view is showing, so an in-body link bar
    // would just repeat it.

    function renderLocal() {
      srcBody.innerHTML = '';
      var wrap = document.createElement('div');
      wrap.className = 'local-ref-html';
      wrap.innerHTML = sourceHtml;
      srcBody.appendChild(wrap);
      // Scroll to the pinpoint anchor: opinion [¶N] markers, or the [*N]
      // star-page marker for page pinpoints like "at 776". A source with
      // neither shows from the top.
      var target = null;
      if (d.pin_anchor) {
        target = wrap.querySelector('#pin-' + d.pin_anchor);
      }
      if (!target && d.page_anchor) {
        // Star-page anchor for page pinpoints ("at 776" → [*776] marker)
        target = wrap.querySelector('#pg-' + d.page_anchor);
      }
      if (!target && d.search_hint) {
        // Statute § section anchor. CSS.escape because case-cite hints
        // contain spaces/dots that would make the selector invalid.
        try { target = wrap.querySelector('#sec-' + CSS.escape(d.search_hint)); }
        catch (e) { target = null; }
      }
      var quoteEl = markQuotes(wrap, d.quotes, target);
      if (target) target.classList.add('pinpoint-active');
      var show = quoteEl || target;
      if (show) setTimeout(function() { show.scrollIntoView({block:'center'}); }, 80);
      if (d.pin_missing) {
        var note = document.createElement('div');
        note.className = 'pin-missing';
        note.textContent = '\u26a0 ' + d.pin_missing;
        wrap.insertBefore(note, wrap.firstChild);
      }
    }

    // Mark the draft's quotations in embedded text. Page and paragraph
    // markers are skipped, so a quotation that runs across a page break is
    // still found; case, quote style, dashes, and spacing are folded. A run
    // not printed as quoted is tried by its opening words. Each run is marked
    // once: at or after the pinpoint if it is there, else where it first
    // appears. Returns the first mark at or after the pinpoint, or null.
    function markQuotes(root, quotes, pinEl) {
      if (!quotes || !quotes.length) return null;
      function fold(ch) {
        ch = foldQ(ch).toLowerCase();
        return '‐‑‒–—―−'.indexOf(ch) > -1 ? '-' : ch;
      }
      // Folded text as an array of characters, each with where it came from.
      function push(chars, map, ch, where) {
        if (/\\s/.test(ch)) {
          if (!chars.length || chars[chars.length - 1] === ' ') return;
          ch = ' ';
        } else if (/[,.;:)]/.test(ch) && chars[chars.length - 1] === ' ') {
          chars.pop(); map.pop();   // "2000 , 707" -> "2000, 707"
        }
        chars.push(ch); map.push(where);
      }
      var chars = [], map = [], pinAt = 0, lastBlock = null, nd;
      var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      while ((nd = walker.nextNode())) {
        if (pinEl && pinEl.contains(nd)) pinAt = chars.length;
        var el = nd.parentElement;
        if (el.closest('.star-anchor, .para-anchor')) continue;
        var block = el.closest('p, blockquote, h1, h2, h3, h4, div');
        if (block !== lastBlock) { push(chars, map, ' ', null); lastBlock = block; }
        for (var i = 0; i < nd.nodeValue.length; i++) {
          push(chars, map, fold(nd.nodeValue[i]), { node: nd, at: i });
        }
      }
      var hay = chars.join('');
      function find(text) {
        var c = [], m = [];
        for (var i = 0; i < text.length; i++) push(c, m, fold(text[i]), null);
        var needle = c.join('').trim();
        if (!needle) return null;
        var at = hay.indexOf(needle, Math.max(0, pinAt - 1));
        if (at < 0) at = hay.indexOf(needle);
        return at < 0 ? null : [at, at + needle.length];
      }
      var spans = [];
      quotes.forEach(function(q) {
        var words = q.trim().split(/\\s+/);
        var hit = find(q) ||
          (words.length > 8 ? find(words.slice(0, 6).join(' ')) : null);
        if (hit && !spans.some(function(s) { return hit[0] < s[1] && s[0] < hit[1]; }))
          spans.push(hit);
      });
      // Last first, so wrapping never moves an offset still to be used.
      spans.sort(function(a, b) { return b[0] - a[0]; });
      var first = null;
      spans.forEach(function(s) {
        var runs = [];
        for (var i = s[0]; i < s[1]; i++) {
          var w = map[i], r = runs[runs.length - 1];
          if (!w) continue;
          if (r && r.node === w.node) r.end = w.at + 1;
          else runs.push({ node: w.node, start: w.at, end: w.at + 1 });
        }
        for (var k = runs.length - 1; k >= 0; k--) {
          var range = document.createRange();
          range.setStart(runs[k].node, runs[k].start);
          range.setEnd(runs[k].node, runs[k].end);
          var mark = document.createElement('span');
          mark.className = 'src-hl';
          range.surroundContents(mark);
          if (k === 0 && s[0] >= pinAt - 1) first = mark;
        }
      });
      return first;
    }

    // The publisher's own text: ndcourts.gov PDF (through the PDF.js viewer
    // when we have one, so the pinpoint ¶ is searched and highlighted),
    // ndlegis.gov chapter/article PDF for N.D.C.C. and N.D.A.C. with
    // #nameddest landing on the section, ndcourts.gov HTML for court rules,
    // ndconst.org HTML for the Constitution.
    function renderOfficial() {
      var host = d.url ? d.url.replace(/^https?:\\/\\//, '').split('/')[0] : '';
      var html = '';
      if (d.viewer_path) {
        var vurl = d.viewer_path;
        if (d.search_term) vurl += '#search=' + encodeURIComponent(d.search_term);
        html = '<iframe src="' + esc(vurl) + '"></iframe>' +
          (d.search_term
            ? '<div class="search-hint">Searching: <code>' +
              esc(d.search_term) + '</code></div>'
            : '');
      } else if (d.iframe_ok) {
        html = '<iframe src="' + esc(d.url) + '"></iframe>';
      } else {
        html = '<div class="no-local">' +
          '<p>' + (d.url ? esc(host) + ' cannot be displayed inline'
                         : 'No source URL for this citation') + '</p>' +
          (d.url ? '<a class="open-tab-btn" href="' + esc(d.url) +
                   '" target="_blank">Open on ' +
                   esc(d.url_label || 'source site') + ' &#x2197;</a>' : '') +
          '</div>';
      }
      srcBody.innerHTML = html;
    }

    // Official-print PDF for U.S. Reports. Normally the case's own pages,
    // extracted at build time into the embedded viewer (opened at the pin,
    // quotation highlighted); otherwise the official PDF itself (LOC scan
    // or supremecourt.gov bound volume) in the browser's viewer. The header
    // URL opens the full PDF at the cited page.
    function renderOfficialPdf() {
      var op = d.official_pdf;
      var note = op.pin_note
          ? '<div class="pin-missing">&#x26a0; ' + esc(op.pin_note) + '</div>'
          : '';
      if (!op.viewer && op.no_frame) {
        // govinfo.gov refuses to be framed; offer the page-precise link.
        srcBody.innerHTML = note + '<div class="no-local">' +
          '<p>' + esc(op.label) + ' cannot be displayed inline</p>' +
          '<a class="open-tab-btn" href="' + esc(op.url) +
          '" target="_blank">Open on ' + esc(op.label) + ' &#x2197;</a>' +
          '</div>';
        return;
      }
      srcBody.innerHTML = note +
        '<iframe src="' + esc(op.viewer || op.url) + '"></iframe>';
    }

    function renderNdlaw() {
      srcBody.innerHTML =
        (d.pin_missing
          ? '<div class="pin-missing">&#x26a0; ' + esc(d.pin_missing) + '</div>'
          : '') +
        '<iframe src="' + esc(d.ndlaw_url) + '"></iframe>';
    }

    function renderPassage() {
      srcBody.innerHTML = '<div class="passage-box">' +
        '<div class="passage-caption">Passage retrieved during citation ' +
        'verification' + (d.pinpoint ? ' (' + esc(d.pinpoint) + ')' : '') +
        ' — full text not embedded</div>' +
        (d.passage_gap
          ? '<div class="pin-missing">&#x26a0; The citation check recorded no text for ' +
            esc(d.passage_gap) + '</div>'
          : '') +
        '<blockquote>' + esc(d.passage) + '</blockquote></div>';
      markQuotes(srcBody.querySelector('blockquote'), d.quotes, null);
    }

    function renderNoSource() {
      srcBody.innerHTML =
        '<div class="no-url">No source URL for this citation</div>';
    }

    // No load-timeout fallback. An earlier version switched to the offline
    // copy if a frame had not loaded in 8s, and it misfired on the first
    // request to a cold server — the reviewer picked ndlaw and silently got
    // the local copy. Slow is not failed, the switch is one click or one keypress
    // away, and a verification tool should never change what you are looking
    // at without being asked.

    // Order here is both the cycle order and the default (modes[0] opens).
    // ndlaw leads for ND authority: it is the only view that opens at the
    // cited ¶ for every authority type, including the statutes and rules that
    // have no local reference and no court PDF. Avalon plays the same role
    // for U.S. Const. cites (the two never coexist on one entry).
    var modes = [];
    if (d.kind === 'authority') {
      // A supplied authority has no reporter, no fetched copy, and usually no
      // stable URL — the embedded PDF page IS the source of truth, so it
      // leads. The detail pane carries the proposition it is cited for.
      var abanner = '<div class="fact-banner ' + d.result + '">' +
        '<b>' + esc(d.result_label) + '</b>' +
        (d.note ? ' \\u2014 ' + esc(d.note) : '') + '</div>';
      (d.sources || []).forEach(function(s) {
        modes.push({
          key: 'suppliedpdf', label: s.label, badge: 'supplied',
          badgeTitle: 'A copy of this authority supplied in the project ' +
                      'directory, embedded at the cited page.',
          url: null,
          render: function() {
            srcBody.innerHTML = abanner + (s.href
              ? '<iframe src="' + esc(s.href) + '"></iframe>'
              : '<div class="no-local"><p>No copy found in the project ' +
                'directory for ' + esc(s.label) + '</p>' +
                (s.quote ? '<blockquote>' + esc(s.quote) + '</blockquote>' : '') +
                '</div>');
          }});
      });
      modes.push({
        key: 'authnote', label: 'Authority detail', badge: d.result,
        badgeTitle: 'What the draft cites this authority for, and the check.',
        url: null,
        render: function() {
          var meta = [d.author, d.volume ? 'vol. ' + d.volume : '', d.year]
            .filter(Boolean).map(esc).join(' \\u00b7 ');
          var q = (d.sources || []).filter(function(s) { return s.quote; })
            .map(function(s) {
              return '<div class="passage-caption">' + esc(s.label) +
                '</div><blockquote>' + esc(s.quote) + '</blockquote>';
            }).join('');
          srcBody.innerHTML = abanner + '<div class="passage-box">' +
            '<div class="passage-caption">' + esc(d.authority) +
            (meta ? ' \\u2014 ' + meta : '') + '</div>' +
            (d.proposition
              ? '<div class="passage-caption">Cited in draft \\u00b6 ' +
                esc(d.para_display || String(d.para_num || '')) +
                ' for</div><blockquote>' + esc(d.proposition) + '</blockquote>'
              : '') +
            q + '</div>';
        }});
    } else if (d.kind === 'fact') {
      // One mode per cited record/brief source (PDF embedded at the cited
      // page with the evidence quote highlighted), then the Pass 4 detail.
      // A composite fact (a count, a negative) carries an evidence table:
      // one row per thing counted, each cell tied to a source by index. The
      // table sits left of the PDF and its cells are the source switcher, so
      // the reviewer sees how much evidence there is before opening any of it.
      var ev = d.evidence || null;
      var srcs = d.sources || [];
      var noteOpen = false;
      // The evidence cells (and the completeness source) are the first
      // nEv sources. j/k walk them in order and only then move to the
      // next or previous entry, so stepping down the list visits every
      // piece of evidence without a second set of keys.
      var nEv = 0;
      if (ev) {
        ev.rows.forEach(function(r) { r.cells.forEach(function(c) {
          if (c && c.src != null) nEv = Math.max(nEv, c.src + 1); }); });
        if (ev.completeness && ev.completeness.src != null)
          nEv = Math.max(nEv, ev.completeness.src + 1);
        window._evCount = nEv;
        window._stepWithin = function(delta) {
          var next = curMode + delta;
          if (curMode >= nEv || next < 0 || next >= nEv) return false;
          setMode(next);
          return true;
        };
      }
      var supportWord = {enumerated: 'enumerated', sampled: 'sampled',
                         absence: 'by absence'}[d.support] || '';
      function bannerHtml() {
        return '<div class="fact-banner ' + d.result +
          (ev && !noteOpen ? ' clamp' : '') + '"' +
          (ev ? ' title="Click to expand or collapse the note"' : '') + '>' +
          '<b>' + esc(d.result_label) + '</b>' +
          (supportWord && d.result_label.toLowerCase().indexOf(supportWord) < 0
            ? ' <i>(' + supportWord + ')</i>' : '') +
          (d.note ? ' \\u2014 ' + esc(d.note) : '') + '</div>' +
          (d.support_warning
            ? '<div class="fact-warn">\\u26a0 <b>Under-supported:</b> ' +
              esc(d.support_warning) + '.</div>' : '');
      }
      function evCell(c, cur) {
        if (!c) return '<td class="ev-cell empty">\\u2014</td>';
        var s = c.src != null ? srcs[c.src] : null;
        if (!s) return '<td class="ev-cell empty"><span class="ev-val">' +
          esc(c.value) + '</span><div class="ev-pin">no source cited</div></td>';
        var q = s.quote || '';
        return '<td class="ev-cell' + (c.src === cur ? ' on' : '') +
          '" data-src="' + c.src + '">' +
          '<span class="ev-val">' + esc(c.value || s.pin) + '</span>' +
          (c.strength === 'inferred'
            ? '<span class="ev-inf" title="This cell rests on an inference, ' +
              'not a direct statement in the source.">\\u25d0 inferred</span>' : '') +
          '<div class="ev-pin">' + esc(s.pin) +
          (s.href ? '' : ' \\u2014 no PDF') + '</div>' +
          (q ? '<div class="ev-q" title="' + esc(q) + '">\\u201c' +
            esc(q) + '\\u201d</div>' : '') +
          '</td>';
      }
      function evTable(cur) {
        var n = ev.rows.length, absence = ev.kind === 'absence';
        var head = '<div class="ev-head"><b>' +
          (absence ? 'Evidence of absence' : 'Evidence') +
          (ev.unit ? ' (' + esc(ev.unit) + ')' : '') + ':</b> ' + n +
          (ev.expected ? ' of ' + ev.expected : '') +
          (absence ? ' searched' : ' enumerated') +
          '. Press j / k to step through the cells, or click one.' +
          (ev.searched ? '<br>Searched: ' + esc(ev.searched) : '') + '</div>';
        // The label column is as wide as its longest label needs, between
        // a date's width and 42% of the table; a longer label wraps.
        var longest = ev.rows.reduce(function(m, r) {
          return Math.max(m, String(r.label || '').length); }, 0);
        var labelW = Math.max(108, Math.min(260, Math.round(longest * 7.3) + 18));
        // Each value column keeps room for a short phrase; a table with
        // more columns than the pane holds scrolls sideways instead of
        // squeezing its words into slivers.
        var minW = 26 + labelW + ev.columns.length * 124;
        var body = '<table class="ev-table" style="min-width:' + minW +
          'px"><tr><th>#</th><th style="width:' +
          labelW + 'px">' + esc(ev.unit || 'Item') + '</th>' +
          ev.columns.map(function(c) { return '<th>' + esc(c) + '</th>'; }).join('') +
          '</tr>' + ev.rows.map(function(r, i) {
            return '<tr><td>' + (i + 1) + '</td><td class="ev-row">' +
              esc(r.label) + '</td>' +
              r.cells.map(function(c) { return evCell(c, cur); }).join('') + '</tr>';
          }).join('') + '</table>';
        var comp = ev.completeness;
        var foot = comp
          ? '<div class="ev-comp' + (comp.src === cur ? ' on' : '') + '"' +
            (comp.src != null ? ' data-src="' + comp.src + '"' : '') +
            '><b>Completeness:</b> ' + esc(comp.basis || 'see source') +
            (comp.src != null && srcs[comp.src]
              ? ' <span class="ev-pin">' + esc(srcs[comp.src].pin) + '</span>' : '') +
            '</div>'
          : (absence ? '' : '<div class="ev-comp"><b>Completeness:</b> not ' +
            'shown. These rows do not prove there were no others.</div>');
        return head + body + foot;
      }
      function paint(cur, right) {
        if (!ev) { srcBody.innerHTML = bannerHtml() + right; return; }
        srcBody.innerHTML = '<div class="ev-split"><div class="ev-left" ' +
          'style="width:' + (window._evWidth || 42) + '%">' + bannerHtml() +
          evTable(cur) + '</div><div class="ev-drag" title="Drag to resize">' +
          '</div><div class="ev-right">' + right + '</div></div>';
        var left = srcBody.querySelector('.ev-left');
        if (!window._evWidth) {
          // No width chosen by the reviewer: fit the table, within limits.
          var tbl = left.querySelector('.ev-table');
          var room = srcBody.querySelector('.ev-split').getBoundingClientRect().width;
          var want = tbl && room ? (parseInt(tbl.style.minWidth, 10) + 14) / room * 100 : 42;
          left.style.width = Math.max(42, Math.min(62, want)) + '%';
        }
        var note = srcBody.querySelector('.fact-banner');
        note.onclick = function() {
          noteOpen = !noteOpen; note.classList.toggle('clamp', !noteOpen);
        };
        srcBody.querySelectorAll('[data-src]').forEach(function(el) {
          el.onclick = function() { setMode(+el.getAttribute('data-src')); };
        });
        var on = srcBody.querySelector('.ev-cell.on, .ev-comp.on');
        if (on && on.scrollIntoView) on.scrollIntoView({block: 'nearest'});
        srcBody.querySelector('.ev-drag').onmousedown = function(e) {
          e.preventDefault();
          var box = srcBody.querySelector('.ev-split').getBoundingClientRect();
          document.body.classList.add('resizing');
          function move(m) {
            var pct = (m.clientX - box.left) / box.width * 100;
            window._evWidth = Math.max(20, Math.min(70, pct));
            left.style.width = window._evWidth + '%';
          }
          function up() {
            document.body.classList.remove('resizing');
            document.removeEventListener('mousemove', move);
            document.removeEventListener('mouseup', up);
          }
          document.addEventListener('mousemove', move);
          document.addEventListener('mouseup', up);
        };
      }
      srcs.forEach(function(s, si) {
        modes.push({
          key: 'record',
          label: (ev ? (si + 1) + '/' + srcs.length + ' \\u00b7 ' : '') + s.label,
          badge: s.kind === 'transcript' ? 'transcript'
               : s.kind === 'media' ? 'recording' : 'record',
          badgeTitle: s.kind === 'transcript'
            ? 'A transcript of a recorded record item, not a PDF. The ' +
              'recording plays above it when the media file is beside ' +
              'the record; listen at the cited time before relying on it.'
            : s.kind === 'media'
            ? 'A recorded record item with no transcript, cued to the ' +
              'cited time.'
            : 'Cited record/brief source, embedded from the case files.',
          badgeCls: 'is-record',
          url: null,
          render: function() {
            paint(si, s.href
              ? '<iframe src="' + esc(s.href) + '"></iframe>'
              : '<div class="no-local"><p>No PDF supplied for ' +
                esc(s.label) + (s.quote
                  ? ' \\u2014 the passage below is the fact-check ' +
                    'ledger\\u2019s quote and was not re-verified against ' +
                    'the source in this page.</p><blockquote>' +
                    esc(s.quote) + '</blockquote>'
                  : '.</p>') +
                '</div>');
          }});
      });
      modes.push({
        key: 'factnote', label: 'Fact-check detail', badge: d.result,
        badgeTitle: 'The Pass 4 fact-check finding for this claim.',
        url: null,
        render: function() {
          var q = (d.sources || []).filter(function(s) { return s.quote; })
            .map(function(s) {
              return '<div class="passage-caption">' + esc(s.label) +
                '</div><blockquote>' + esc(s.quote) + '</blockquote>';
            }).join('');
          paint(-1,
            '<div class="passage-box">' +
            '<div class="passage-caption">Claim (draft \\u00b6 ' +
            esc(d.para_display || String(d.para_num || '')) +
            ')</div><blockquote>' + esc(d.claim) + '</blockquote>' + q +
            '</div>');
        }});
    } else {
    if (d.ndlaw_url) modes.push({
      key: 'ndlaw', label: 'ndlaw.org', badge: 'unofficial',
      badgeTitle: 'Compiled copy, not an official source. Verify against the '
                + 'official text before relying on it.',
      url: d.ndlaw_url, render: renderNdlaw});
    if (d.avalon_url) modes.push({
      // Default reading pane for U.S. Const. cites: the only reliable
      // Constitution source that allows framing, opened at the cited
      // section anchor. congress.gov stays the official (link-out) mode.
      key: 'avalon', label: 'Avalon (Yale)', badge: 'unofficial',
      badgeTitle: 'Yale Law Library\\'s Avalon Project transcription, not '
                + 'an official source. Verify against the official text '
                + 'before relying on it.',
      url: d.avalon_url, render: function() {
        srcBody.innerHTML = '<iframe src="' + esc(d.avalon_url) + '"></iframe>';
      }});
    if (d.official_pdf) modes.push({
      key: 'officialpdf', label: d.official_pdf.label,
      badge: d.official_pdf.badge, badgeCls: d.official_pdf.badge_cls,
      badgeTitle: d.official_pdf.title,
      url: d.official_pdf.url, render: renderOfficialPdf});
    // Many sites (courtlistener.com, state court sites) refuse to be framed.
    // A pane that can only say so must not stand in front of the text itself:
    // the text leads, and its header carries the link to the site.
    var framable = !!(d.viewer_path || d.iframe_ok);
    var haveText = !!(sourceHtml || d.passage || d.authority_pdf);
    var siteLink = framable ? null : d.url;
    if (d.url && (framable || !haveText)) modes.push({
      key: 'weburl', label: d.url_label || 'Web source',
      badge: d.url_badge || 'unofficial', badgeCls: d.url_badge_cls || '',
      badgeTitle: d.url_badge_title || '',
      url: d.url, render: renderOfficial});
    if (d.authority_pdf) modes.push({
      key: 'authpdf', label: 'Local PDF', badge: 'pdf',
      badgeTitle: 'A PDF copy of this authority from the project directory.',
      url: siteLink || d.authority_pdf.external || null,
      render: function() {
        srcBody.innerHTML =
          '<iframe src="' + esc(d.authority_pdf.href) + '"></iframe>';
      }});
    if (sourceHtml) modes.push({
      key: 'local',
      label: (d.source_trust || {}).label ? d.source_trust.label
        : siteLink && (d.source_trust || {}).origin === 'web-fetch' && d.url_label
        ? d.url_label + ' text' : 'Local reference',
      badge: localBadge(d).badge, badgeTitle: localBadge(d).title,
      url: siteLink, render: renderLocal});
    else if (d.passage) modes.push({
      key: 'passage', label: 'Verification passage', badge: 'excerpt',
      badgeTitle: 'The exact text the citation check relied on.',
      url: d.url, render: renderPassage});
    }
    if (!modes.length) modes.push({
      key: 'none', label: 'Source', badge: '', badgeTitle: '',
      url: null, render: renderNoSource});

    var curMode = 0;
    function setMode(i) {
      curMode = ((i % modes.length) + modes.length) % modes.length;
      var m = modes[curMode];
      var cycles = modes.length > 1;
      modeBtn.textContent = m.label;
      // Labels containing a dot are domains or citation forms ("ndcourts.gov",
      // "U.S. Reports (LOC)") — show them as written, not uppercased.
      modeBtn.className = 'ptitle src-mode mode-' + m.key +
        (m.label.indexOf('.') > -1 ? ' is-domain' : '') +
        (cycles ? ' cycles' : '');
      modeBtn.disabled = !cycles;
      modeBtn.title = cycles
        ? 'Showing ' + m.label + ' — click for '
          + modes[(curMode + 1) % modes.length].label
        : m.label;
      if (m.badge) {
        modeBadge.hidden = false;
        modeBadge.textContent = m.badge;
        modeBadge.title = m.badgeTitle;
        modeBadge.className = 'src-badge ' + (m.badgeCls !== undefined
          ? m.badgeCls : 'is-' + m.key.replace('local', 'offline'));
      } else {
        modeBadge.hidden = true;
      }
      if (m.url) {
        urlLink.href = m.url;
        var shown = m.url.replace(/^https?:\\/\\//, '');
        try { shown = decodeURI(shown); } catch (e) { /* keep it encoded */ }
        urlLink.textContent = shown;
      } else {
        urlLink.removeAttribute('href');
        urlLink.textContent = m.key === 'local'
          ? 'local copy — no network needed' : '';
      }
      m.render();
    }
    modeBtn.onclick = function() { if (modes.length > 1) setMode(curMode + 1); };
    // Keyboard reaches the same control: l forward, h back (the keys that
    // used to jump straight to the web and local views).
    window._cycleSource = function(delta) {
      if (modes.length > 1) setMode(curMode + (delta || 1));
    };
    // Arriving from below (k) lands on the last evidence cell, so walking
    // back up the list retraces the table in reverse.
    setMode(enterAtEnd && window._evCount ? window._evCount - 1 : 0);

    // Buttons
    updateButtons(cs.status);

    // Counter
    document.querySelector('.counter').textContent = (idx + 1) + ' / ' + DATA.length;
    updateProgress();
  }

  function updateButtons(status) {
    document.querySelector('.v-btn').classList.toggle('active', status === 'verified');
    document.querySelector('.f-btn').classList.toggle('active', status === 'flagged');
    document.querySelector('.s-btn').classList.toggle('active', status === 'skipped');
  }

  function setStatus(status, advance) {
    const cs = getCiteState(currentIdx);
    const newStatus = cs.status === status ? null : status;
    setCiteState(currentIdx, 'status', newStatus);
    updateButtons(newStatus);

    // Update sidebar dot
    const itemEl = citeItemEl(currentIdx);
    if (itemEl) {
      itemEl.querySelector('.dot').className =
        'dot' + (newStatus ? ' ' + newStatus : '');
    }
    updateProgress();

    // Auto-advance to next citation if enabled and status was set (not cleared)
    if (advance && newStatus && autoAdvance && currentIdx < DATA.length - 1) {
      setTimeout(function() { navigate(currentIdx + 1); }, 120);
    }
  }

  function updateProgress() {
    let verified = 0;
    DATA.forEach((_, i) => {
      const cs = getCiteState(i);
      if (cs.status === 'verified') verified++;
    });
    document.querySelector('.progress-fill').style.width =
      (verified / DATA.length * 100) + '%';
    document.querySelector('.header-meta span').textContent =
      verified + ' of ' + DATA.length + ' verified';
  }

  // Keyboard
  document.addEventListener('keydown', (e) => {
    if (e.target.tagName === 'INPUT') {
      if (e.key === 'Escape') { e.target.blur(); return; }
      return;
    }
    if (e.key === 'j' || e.key === 'ArrowDown') {
      e.preventDefault();
      if (!(window._stepWithin && window._stepWithin(1))) navigate(currentIdx + 1);
    }
    else if (e.key === 'k' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (!(window._stepWithin && window._stepWithin(-1))) navigate(currentIdx - 1, true);
    }
    else if (e.key === 'v') setStatus('verified', true);
    else if (e.key === 'f') setStatus('flagged', true);
    else if (e.key === 's') setStatus('skipped', true);
    else if (e.key === ' ' || e.key === 'Enter') {
      e.preventDefault(); setStatus('verified', true);
    }
    else if (e.key === 'a') {
      autoAdvance = !autoAdvance;
      updateAutoAdvanceIndicator();
    }
    else if (e.key === 'l') { if (window._cycleSource) window._cycleSource(1); }
    else if (e.key === 'h') { if (window._cycleSource) window._cycleSource(-1); }
    else if (e.key === 'n') { e.preventDefault(); document.getElementById('notes-input').focus(); }
    else if (e.key === '?') toggleHelp();
    else if (e.key === 'Escape') closeHelp();
  });

  // Keep j/k working: embedded frames (Chrome's PDF viewer, PDF.js with
  // #search) grab keyboard focus when they finish loading, which silently
  // routes every subsequent keypress into the frame. Reclaim focus when a
  // frame takes it uninvited; respect a deliberate click into the pane.
  // "Uninvited" = the frame loaded within the last moment (load-time
  // focus steal) or the pointer is not even over a frame (programmatic
  // steal). A deliberate click leaves focus in the frame — clicking
  // anywhere outside it hands the keys back.
  var lastFrameLoad = 0;
  var pointerInFrame = false;
  document.addEventListener('load', function(e) {
    if (e.target && e.target.tagName === 'IFRAME') lastFrameLoad = Date.now();
  }, true);
  document.addEventListener('mouseover', function(e) {
    if (e.target.tagName === 'IFRAME') pointerInFrame = true;
  });
  document.addEventListener('mouseout', function(e) {
    if (e.target.tagName === 'IFRAME') pointerInFrame = false;
  });
  window.addEventListener('blur', function() {
    setTimeout(function() {
      var ae = document.activeElement;
      if (ae && ae.tagName === 'IFRAME' &&
          (Date.now() - lastFrameLoad < 1500 || !pointerInFrame)) {
        ae.blur();
        window.focus();
      }
    }, 0);
  });

  // Button clicks
  document.querySelector('.v-btn').addEventListener('click', () => setStatus('verified', true));
  document.querySelector('.f-btn').addEventListener('click', () => setStatus('flagged', true));
  document.querySelector('.s-btn').addEventListener('click', () => setStatus('skipped', true));

  // Help modal
  function toggleHelp() {
    document.querySelector('.help-overlay').classList.toggle('visible');
  }
  function closeHelp() {
    document.querySelector('.help-overlay').classList.remove('visible');
  }
  document.querySelector('.help-overlay').addEventListener('click', (e) => {
    if (e.target === document.querySelector('.help-overlay')) closeHelp();
  });

  // Resize handle (draft / source split)
  const handle = document.querySelector('.resize-handle');
  const draftPane = document.querySelector('.pane-draft');
  const split = document.querySelector('.split');
  let dragging = false;

  handle.addEventListener('mousedown', (e) => {
    dragging = true;
    document.body.classList.add('resizing');
    e.preventDefault();
  });
  document.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    const rect = split.getBoundingClientRect();
    const pct = ((e.clientY - rect.top) / rect.height) * 100;
    const clamped = Math.max(15, Math.min(85, pct));
    draftPane.style.flex = '0 0 ' + clamped + '%';
    saveLayout({ splitPct: clamped });
  });
  document.addEventListener('mouseup', () => {
    if (!dragging) return;
    dragging = false;
    document.body.classList.remove('resizing');
  });

  // Sidebar splitter
  const SIDEBAR_DEFAULT = 280;
  const SIDEBAR_MIN = 160;
  const sidebar = document.querySelector('.sidebar');
  const sideHandle = document.querySelector('.sidebar-resize');
  let sideDragging = false;

  // Never let the sidebar crowd out the content pane on a narrow window.
  function sidebarMax() {
    return Math.max(SIDEBAR_MIN, Math.round(window.innerWidth * 0.6));
  }
  function setSidebarWidth(px, persist) {
    const w = Math.round(Math.max(SIDEBAR_MIN, Math.min(sidebarMax(), px)));
    sidebar.style.width = w + 'px';
    if (persist) saveLayout({ sidebarW: w });
    return w;
  }

  sideHandle.addEventListener('mousedown', (e) => {
    sideDragging = true;
    sideHandle.classList.add('dragging');
    document.body.classList.add('resizing');
    e.preventDefault();
  });
  document.addEventListener('mousemove', (e) => {
    if (!sideDragging) return;
    setSidebarWidth(e.clientX - sidebar.getBoundingClientRect().left, true);
  });
  document.addEventListener('mouseup', () => {
    if (!sideDragging) return;
    sideDragging = false;
    sideHandle.classList.remove('dragging');
    document.body.classList.remove('resizing');
  });
  sideHandle.addEventListener('dblclick', () => {
    setSidebarWidth(SIDEBAR_DEFAULT, true);
  });

  // Layout is persisted next to the review state but under its own key, so
  // clearing one never disturbs the other.
  function saveLayout(patch) {
    try {
      const cur = JSON.parse(localStorage.getItem(LAYOUT_KEY) || '{}');
      localStorage.setItem(LAYOUT_KEY, JSON.stringify(
        Object.assign(cur, patch)));
    } catch(e) {}
  }
  (function restoreLayout() {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(LAYOUT_KEY) || '{}'); }
    catch(e) {}
    if (saved.sidebarW) setSidebarWidth(saved.sidebarW, false);
    if (saved.splitPct) draftPane.style.flex = '0 0 ' + saved.splitPct + '%';
  })();

  // A restored width can exceed the cap after the window shrinks.
  window.addEventListener('resize', () => {
    if (sidebar.offsetWidth > sidebarMax()) {
      setSidebarWidth(sidebar.offsetWidth, false);
    }
  });

  // ---- Review state round-trip --------------------------------------
  // The page cannot write to disk (the File System Access API needs a secure
  // context; file:// is not one), so the export travels through the case
  // folder the reviewer already has open. The payload carries what identifies
  // each entry to a reader — paragraph and occurrence, never the character
  // offset — because offsets move when the draft is edited and a mark
  // restored onto the wrong citation is worse than a mark lost.

  function reviewPayload() {
    const entries = DATA.map((d, i) => {
      const cs = getCiteState(i);
      const base = {
        kind: d.kind === 'fact' ? 'fact' : 'cite',
        para_num: d.para_num != null ? d.para_num : null,
        occurrence: d.occurrence || 0,
        status: cs.status || null,
        notes: cs.notes || ''
      };
      if (d.kind === 'fact') {
        base.claim = d.claim;
        base.machine_result = d.result_label || null;
        base.support = d.support || null;
        base.support_warning = d.support_warning || null;
      } else {
        base.cite_text = d.cite_text;
        base.cite_type = d.cite_type || null;
        base.authority = d.authority || null;
        base.url = d.url || null;
        if (d.parallel_status) base.parallel_status = d.parallel_status;
      }
      return base;
    });
    const tally = {total: entries.length, verified: 0, flagged: 0,
                   skipped: 0, unreviewed: 0};
    entries.forEach(e => {
      tally[(e.status === 'verified' || e.status === 'flagged' ||
             e.status === 'skipped') ? e.status : 'unreviewed'] += 1;
    });
    return {
      schema: 'jetredline/cite-review-state',
      schema_version: 1,
      case_id: META.case_id,
      title: META.title,
      draft_sha256: META.draft_sha256,
      generated: META.generated,
      exported: new Date().toISOString(),
      counts: tally,
      entries: entries
    };
  }

  function stateFilename() {
    const d = new Date(), z = n => String(n).padStart(2, '0');
    const stamp = d.getFullYear() + z(d.getMonth() + 1) + z(d.getDate()) +
                  '-' + z(d.getHours()) + z(d.getMinutes()) + z(d.getSeconds());
    const safe = (META.case_id || 'review')
      .replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '') || 'review';
    return 'cite-review-state__' + safe + '__' + stamp + '.json';
  }

  function flashStatus(msg) {
    const el = document.getElementById('save-status');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('show');
    setTimeout(() => el.classList.remove('show'), 6000);
  }

  window.exportReviewState = function() {
    const name = stateFilename();
    const blob = new Blob([JSON.stringify(reviewPayload(), null, 2)],
                          {type: 'application/json'});
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 30000);
    flashStatus('Saved ' + name + ' — put it in the case folder.');
  };

  // Clipboard path, for when the download folder is awkward to reach: paste
  // straight back into the chat and let the skill file it.
  window.copyReviewState = function() {
    const text = JSON.stringify(reviewPayload(), null, 2);
    const done = () => flashStatus('Review copied — paste it back to file it.');
    const fail = () => {
      // execCommand is deprecated but still the only path on a file:// page
      // in browsers that gate navigator.clipboard on a secure context.
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      flashStatus(ok ? 'Review copied — paste it back to file it.'
                     : 'Could not copy. Use Export instead.');
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, fail);
    } else {
      fail();
    }
  };

  // Auto-advance indicator
  function updateAutoAdvanceIndicator() {
    var el = document.getElementById('auto-advance-indicator');
    if (el) el.textContent = autoAdvance ? 'auto-advance ON' : 'auto-advance OFF';
  }

  // Init first citation
  navigate(0);
  updateAutoAdvanceIndicator();
  if (resumed) {
    flashStatus('Restored ' + resumed + ' mark(s) from the previous review.');
  }
})();
"""


_NW_RE = re.compile(r"N\.W\.\s*[23]d")
_SCT_RE = re.compile(r"S\.\s*Ct\.")
_LED_RE = re.compile(r"L\.\s*Ed\.")


def _dedup_parallel_citations(
        citations: list[dict],
        verdicts: dict | None = None) -> tuple[list[dict], dict[str, str]]:
    """Remove secondary parallel citations from the list.

    Rules (type-based, no reliance on parallel_cite directionality):
    - regional_reporter (N.W.2d/3d) that has a parallel_cite -> drop it
    - federal_reporter matching S.Ct. or L.Ed. -> always drop
    - Any citation whose parallel_cite points to a primary already kept
      and the citation itself is a reporter (not neutral/U.S.) -> drop

    ``verdicts`` maps a folded citation to the ``parallel_check.Verdict`` for
    its group.  A group whose members do not demonstrably name the same case
    is **not** collapsed: dropping the wrong half of a bad pairing is how such
    an error escapes review entirely.  Every entry is annotated with its
    group's status so the page can badge it.

    Returns (kept entries, alias map of dropped norm -> its kept parallel
    norm) so consumers can fold occurrences citing the dropped form into
    the primary authority's group.
    """
    verdicts = verdicts or {}

    def verdict_for(norm: str):
        return verdicts.get(_pcheck.fold(norm))

    # Annotate first, so a flagged group carries its finding onto every row
    # it kept — including the lead cite the reviewer actually opens.
    for c in citations:
        v = verdict_for(c.get("normalized", ""))
        if v is not None:
            c["parallel_status"] = v.status
            if v.detail:
                c["parallel_detail"] = v.detail

    # First appearance of each normalized form, for electing a lead when a
    # parallel cycle has to be broken.
    order: dict[str, int] = {}
    for idx, c in enumerate(citations):
        order.setdefault(c.get("normalized", ""), idx)

    skip_norms: set[str] = set()
    alias: dict[str, str] = {}
    for c in citations:
        norm = c.get("normalized", "")
        ct = c.get("cite_type", "")
        pc = c.get("parallel_cite", "")

        # An unresolved or contradicted group keeps every member as its own
        # review row. Nothing is hidden behind a collapse that was not earned.
        v = verdict_for(norm)
        if v is not None and v.blocks_collapse:
            continue

        # N.W.2d/3d parallel of a neutral cite -> drop
        if ct == "regional_reporter" and _NW_RE.search(norm) and pc:
            skip_norms.add(norm)
            alias[norm] = pc
            continue

        # S.Ct. -> always drop (SCOTUS parallel)
        if ct == "federal_reporter" and _SCT_RE.search(norm):
            skip_norms.add(norm)
            if pc:
                alias[norm] = pc
            continue

        # L.Ed. -> always drop (SCOTUS parallel)
        if ct == "federal_reporter" and _LED_RE.search(norm):
            skip_norms.add(norm)
            if pc:
                alias[norm] = pc
            continue

        # Old ND cases cited only by N.W.2d (no neutral) with no parallel
        # -> keep (e.g., 543 N.W.2d 491 for pre-1997 ND cases)

    # Collapse alias chains (dropped -> dropped -> kept).
    #
    # Guard against cycles. jetcite links parallels pairwise, so a S. Ct. and
    # an L. Ed. cite whose U.S. cite went unlinked (a pin page between them
    # breaks the chain) each name the other as their parallel. Both match a
    # drop rule, so the alias map contains A -> B and B -> A, and an
    # unguarded walk spins forever. Worse, dropping every member would delete
    # the authority from review altogether — so elect a lead and keep it.
    for norm in list(alias):
        if norm not in alias:
            continue
        target = alias[norm]
        seen = {norm}
        while target in alias and target not in seen:
            seen.add(target)
            target = alias[target]
        if target in seen:
            cycle = sorted(seen, key=lambda n: order.get(n, 1 << 30))
            lead = next((n for n in cycle if n not in skip_norms), cycle[0])
            skip_norms.discard(lead)
            for n in cycle:
                alias[n] = lead
            alias.pop(lead, None)
            continue
        alias[norm] = target

    removed = len(skip_norms)
    if removed:
        print(f"  Removed {removed} parallel citations", file=sys.stderr)
    return ([c for c in citations if c.get("normalized") not in skip_norms],
            alias)


def _via_key(s: str) -> str:
    """Normalize a citation string for matching against the via map."""
    return " ".join((s or "").split()).casefold()


# A first party that is a government or the State is not how a case is called
# for short; the short form names the other side (State v. Baker -> Baker).
_GOV_PARTY_RE = re.compile(
    r"^(?:State(?: of [A-Z][\w .]*)?|United States(?: of America)?|People|"
    r"Commonwealth|City of .+|County of .+|[A-Z][\w.]* County|"
    r"North Dakota .+|N\.D\. .+|Workforce Safety .+)$")
_CAPTION_PREFIX_RE = re.compile(
    r"^(?:In re|In the Matter of|Matter of|In the Interest of|Interest of)\s",
    re.IGNORECASE)


def _short_case_name(caption: str | None) -> str | None:
    """The short form a reader would call a case by, from its caption.

    "Bice, et al. v. Petro-Hunt, L.L.C., et al." -> "Bice";
    "State v. Baker" -> "Baker". A caption with no "v." ("Estate of Hogen")
    is returned whole, less any trailing "et al.". Returns None for an
    empty caption.
    """
    cap = " ".join((caption or "").split()).strip(" ,;")
    if not cap:
        return None
    if " v. " not in cap:
        return re.sub(r",?\s+et al\.?$", "", cap) or None
    first, second = cap.split(" v. ", 1)
    # jetcite sometimes carries the word before a case name into its
    # antecedent ("In Bice v. Petro-Hunt"); "In re" captions have no " v. ".
    first = re.sub(r"^In\s+(?=[A-Z])", "", first)
    party = first

    def head(p: str) -> str:
        return re.split(r",\s|\s+et al\b", p, maxsplit=1)[0].strip(" ,;")

    if _GOV_PARTY_RE.match(head(first)) and head(second):
        party = second
    return head(party) or None


def _assign_short_names(entries: list[dict]) -> None:
    """Give every citation entry its authority's short case name.

    The caption comes from ndlaw (``case_name``) when any occurrence of the
    authority has one; otherwise from a draft antecedent that is a whole
    caption (contains " v. " or a recognized prefix), since jetcite's
    antecedent can be a fragment ("Inc."). Id. and repeat rows share their
    authority's name, which is the point: the header says what Id. means.
    """
    captions: dict[str, str] = {}
    for e in entries:
        key = e.get("authority")
        if key and e.get("case_name") and key not in captions:
            captions[key] = e["case_name"]
    for e in entries:
        key = e.get("authority")
        ant = e.get("antecedent_name") or ""
        if key and key not in captions and (
                " v. " in ant or _CAPTION_PREFIX_RE.match(ant)):
            captions[key] = ant
    for e in entries:
        cap = captions.get(e.get("authority") or "")
        e["full_name"] = cap
        e["short_name"] = _short_case_name(cap)


def _find_passage(passages: list[dict], cite: str, para_span: tuple[int, int] | None,
                  page_span: tuple[int, int] | None) -> tuple[str | None, str | None]:
    """Find a Pass 3B verification passage for a citation occurrence.

    Returns (text, what the pinpoint names that the ledger has no text for).

    ``passages`` is a list of {"cite", "paragraph"|"page", "text"} objects
    written by the Pass 3B subagent as it verifies pinpoints. Matching is by
    citation (any short whitespace variance tolerated) plus the paragraph or
    page numbers; a cite-level passage (no paragraph/page) matches when the
    occurrence has no pinpoint either.

    A range may be recorded whole ("7-9") or one paragraph at a time, and a
    single pinpoint may fall inside a recorded range. The closest single
    entry that holds the whole pinpoint wins; failing that, the entries that
    hold parts of it are joined in order.
    """
    want_cite = _via_key(cite)
    mine = [p for p in passages if _via_key(str(p.get("cite", ""))) == want_cite]
    want = para_span or page_span
    if not want:
        return next((p.get("text") for p in mine
                     if not p.get("paragraph") and not p.get("page")), None), None
    key = "paragraph" if para_span else "page"
    found = [(span, p["text"]) for p in mine
             if p.get("text") and (span := _pin_span(p.get(key), whole=True))]
    holds = [f for f in found if f[0][0] <= want[0] and want[1] <= f[0][1]]
    if holds:
        return min(holds, key=lambda f: f[0][1] - f[0][0])[1], None

    texts, gaps, at = [], [], want[0]    # at: the first number not yet covered
    for (first, last), text in sorted(found, key=lambda f: f[0]):
        if last < at or first > want[1]:
            continue
        if first > at:
            gaps.append(_span_label(at, first - 1, bool(para_span)))
        mark = f"[{'¶' if para_span else '*'}{first}]"
        texts.append(text if text.lstrip().startswith(mark) else f"{mark} {text}")
        at = last + 1
    if not texts:
        return None, None
    if at <= want[1]:
        gaps.append(_span_label(at, want[1], bool(para_span)))
    return "\n\n".join(texts), ", ".join(gaps) or None


_QTRANS = str.maketrans({"‘": "'", "’": "'", "“": '"',
                         "”": '"', " ": " "})


def _find_quote_position(pp_text: str, quote_text: str) -> int | None:
    """Locate a verbatim draft quote; length-preserving quote/nbsp folding
    keeps the returned offset valid against the original text."""
    if not quote_text:
        return None
    i = pp_text.find(quote_text)
    if i == -1:
        i = pp_text.translate(_QTRANS).find(quote_text.translate(_QTRANS))
    return i if i >= 0 else None


# ---------------------------------------------------------------------------
# U.S. Reports: the case's official pages, extracted and embedded
# ---------------------------------------------------------------------------

def _us_authority_key(c: dict) -> str:
    """The first-occurrence cite a U.S. Reports entry refers to."""
    return c.get("parent_normalized") or c.get("normalized") or c["cite_text"]


def _build_us_extracts(citations: list[dict], output_path: Path,
                       link_pdfs: bool = False,
                       cache_dir: Path | None = None) -> dict[str, dict]:
    """One official-print extract per cited U.S. Reports case.

    jetcite links the official print as a whole PDF: a Library of Congress
    per-case scan (vols 1-578) or the Court's bound volume (579-587), which
    runs past 1,000 pages and opens at its front matter. This cuts the
    case's own pages out (usreports_pdf.py maps printed page numbers to PDF
    pages) and embeds them in the PDF.js viewer, so each pin opens on its
    page with the draft's quotation highlighted. With --link-pdfs nothing is
    embedded; the extract still supplies the #page= for the external link.

    Returns {authority cite: {"extract": CaseExtract, "viewer": href|None}}.
    Any failure leaves the citation on the plain official link.
    """
    import tempfile
    out: dict[str, dict] = {}
    seen: set[str] = set()
    pdf_dir = output_path.parent / (output_path.stem + "_pdfs")
    with tempfile.TemporaryDirectory() as td:
        for c in citations:
            url = c.get("official_pdf_url")
            key = _us_authority_key(c)
            if not url or key in seen:
                continue
            seen.add(key)
            vf = _usr.parse_us_cite(key)
            if not vf:
                continue
            vol, first = vf
            print(f"  U.S. Reports: extracting {vol} U.S. {first} from "
                  f"{urlparse(url).netloc} ...", file=sys.stderr)
            ex = _usr.build_extract(vol, first, Path(td) / f"{vol}_{first}.pdf",
                                    url=url, cache_dir=cache_dir)
            if not ex:
                continue
            info = {"extract": ex, "viewer": None}
            if not link_pdfs:
                pdf_dir.mkdir(exist_ok=True)
                viewer = pdf_dir / f"US_{vol}_{first}.html"
                viewer.write_text(
                    _pdfjs_viewer_template().replace(
                        "__PDF_BASE64__",
                        base64.b64encode(ex.pdf.read_bytes()).decode("ascii")),
                    encoding="utf-8")
                info["viewer"] = viewer.relative_to(
                    output_path.parent).as_posix()
            print(f"    pp. {ex.first_page}-{ex.last_page} ({ex.n_pages} "
                  f"PDF pages, from PDF page {ex.source_start})",
                  file=sys.stderr)
            out[key] = info
    return out


# govinfo.gov: Public Laws, Statutes at Large, Federal Register
# ---------------------------------------------------------------------------

def _build_gov_docs(citations: list[dict], output_path: Path,
                    link_pdfs: bool = False,
                    cache_dir: Path | None = None) -> dict[str, dict]:
    """One downloaded govinfo PDF per cited Pub. L., Stat. or Fed. Reg. cite.

    govinfo forbids framing and sends no CORS header, so its PDFs cannot be
    shown in the pane straight from govinfo.gov. govinfo_pdf.py resolves the
    link service to the document and the cited page's place in it and
    downloads the PDF, which is embedded in the PDF.js viewer here. With
    --link-pdfs nothing is downloaded or embedded; the resolved #page= still
    sharpens the link-out. A whole-issue Federal Register (before the
    mid-1990s) is never downloaded.

    Returns {authority cite: {"doc": GovDoc, "viewer": href|None}}. Any
    failure leaves the citation on its plain govinfo link.
    """
    out: dict[str, dict] = {}
    seen: set[str] = set()
    pdf_dir = output_path.parent / (output_path.stem + "_pdfs")
    for c in citations:
        url = c.get("url")
        key = _us_authority_key(c)
        if not _gov.link_kind(url) or key in seen:
            continue
        seen.add(key)
        print(f"  govinfo: resolving {key} ...", file=sys.stderr)
        doc = _gov.build(url, cache_dir=cache_dir, download=not link_pdfs)
        if not doc:
            continue
        info = {"doc": doc, "viewer": None}
        if doc.pdf and not link_pdfs:
            pdf_dir.mkdir(exist_ok=True)
            stem = re.sub(r"[^A-Za-z0-9]+", "_", key).strip("_")
            viewer = pdf_dir / f"GOV_{stem}.html"
            viewer.write_text(
                _pdfjs_viewer_template().replace(
                    "__PDF_BASE64__",
                    base64.b64encode(doc.pdf.read_bytes()).decode("ascii")),
                encoding="utf-8")
            info["viewer"] = viewer.relative_to(output_path.parent).as_posix()
        out[key] = info
    return out


def _bb_page(n: int) -> str:
    """A page number as Bluebook prints it: commas from five digits."""
    return f"{n:,}" if n >= 10000 else str(n)


def _gov_official_pdf(info: dict, c: dict, pinpoint: str | None,
                      viewer_href) -> dict:
    """The pane's official-PDF entry for a govinfo citation."""
    doc = info["doc"]
    page_src = c.get("pin_page")
    if not page_src and pinpoint and re.match(r"(?i)at\s+\*?\d", pinpoint):
        page_src = pinpoint
    pin_note = None
    ep = None
    if doc.whole_issue:
        pg = _gov.parse_page(page_src) or doc.first_page
        pin_note = ("govinfo publishes this volume of the Federal Register "
                    "as whole daily issues and cannot open one at a cited "
                    f"page; look for page {_bb_page(pg)} in the issue."
                    if pg else None)
    elif doc.kind == "plaw":
        sec = _gov.parse_section(pinpoint)
        if sec and doc.page_texts:
            ep = doc.section_page(sec)
            if not ep:
                pin_note = (f"\u00a7 {sec} was not found in the Public Law's "
                            "text; opened at its first page.")
    else:
        pg = _gov.parse_page(page_src)
        if pg:
            ep = doc.pdf_page(pg)
            if not ep:
                last = doc.last_page
                pin_note = (
                    f"Page {_bb_page(pg)} is not in this document as govinfo "
                    f"publishes it (pp. {_bb_page(doc.first_page)}\u2013"
                    f"{_bb_page(last)}); opened at the cited first page."
                    if last and doc.first_page else
                    f"Page {_bb_page(pg)} could not be placed in this "
                    "document; opened at the cited first page.")
        if not ep:
            ep = doc.start
    url = doc.url_at(ep or doc.start)
    viewer = (viewer_href(info["viewer"], ep or doc.start, c.get("position"))
              if info.get("viewer") else None)
    label, badge, badge_cls, title = _url_source_info(url)
    if viewer:
        title = (f"{title} Downloaded from govinfo for this review (govinfo "
                 "does not allow its PDFs to be embedded); the link opens "
                 "govinfo's copy at the same page.")
    return {"url": url, "label": label, "badge": badge,
            "badge_cls": badge_cls or "is-official", "title": title,
            "viewer": viewer, "pin_note": pin_note,
            # govinfo refuses framing: without a viewer, link out instead.
            "no_frame": True}


_DRAFT_QUOTE_RE = re.compile(r"\u201c([^\u201d]+)\u201d|\"([^\"]+)\"")


def _draft_quote_runs(pp_text: str, start: int, end: int) -> list[str]:
    """The quotations a citation supports, as runs its source should hold.

    The quotations are those in the draft between the previous citation (or
    the paragraph start) and this one. Each is split at brackets and
    ellipses into runs the source prints verbatim, longest first.
    """
    terms: list[str] = []
    for m in _DRAFT_QUOTE_RE.finditer(pp_text[start:end]):
        q = m.group(1) or m.group(2) or ""
        # The closing period or comma inside the marks is usually the draft's.
        terms.extend(s.rstrip(".,;: ") for s in _usr.quote_segments(q, min_words=2))
    return sorted(terms, key=len, reverse=True)


def _draft_quote_terms(pp_text: str, start: int, end: int) -> str:
    """Highlight candidates for the PDF viewer: the quotation runs, with the
    opening words of the longest as a last resort for a quotation that
    crosses a page break. Returned ||-joined, the viewer's candidate form.
    """
    terms = _draft_quote_runs(pp_text, start, end)
    if not terms:
        return ""
    words = terms[0].split()
    if len(words) > 8:
        terms.append(" ".join(words[:6]))
    joined, out = 0, []
    for t in terms:
        if joined + len(t) > 600:
            break
        out.append(t)
        joined += len(t) + 2
    return "||".join(out)


def _expand_pin_lists(citations: list[dict], pp_text: str) -> list[dict]:
    """One review entry per pinpoint: "Id. ¶¶ 7, 12" becomes two.

    jetcite reports a citation once and its pinpoint list in ``pins``. The
    page needs an entry for each: each pinpoint supports its own part of the
    sentence, opens at its own place, and earns its own mark. A single entry
    would let ¶ 7 be marked verified and ¶ 12 pass unseen.

    The first entry keeps the citation's own text and position, so marks from
    a review made before lists were split restore onto the pinpoint they were
    made for. The others are named by the whole list plus their own pinpoint,
    which no other citation in the paragraph can share. Each carries
    ``pin_list``, what the page needs to show where it is in the list.
    """
    out: list[dict] = []
    for c in citations:
        pins, pos = c.get("pins") or [], c.get("position")
        end = pins[-1]["position"] + pins[-1]["length"] if pins else 0
        if (len(pins) < 2 or not isinstance(pos, int)
                or not pp_text.startswith(c["cite_text"], pos)
                or pins[0]["position"] < pos or end > len(pp_text)):
            out.append(c)
            continue
        whole = pp_text[pos:end]
        for n, p in enumerate(pins, 1):
            para = p["kind"] == "paragraph"
            label = ("¶ " if para else "at ") + p["value"]
            e = dict(c)
            if n > 1:
                e.update(cite_text=f"{whole} [{label}]", position=p["position"],
                         pinpoint=label,
                         pin_paragraph=p["value"] if para else None,
                         pin_page=None if para else p["value"])
            e["cite_position"] = pos
            e["pin_list"] = {
                "text": whole, "n": n, "of": len(pins), "label": label,
                "start": p["position"] - pos, "length": p["length"],
            }
            out.append(e)
    return out


def _build_html(title: str, citations: list[dict], paragraphs: list[dict],
                file_key: str, opinion_text: str,
                viewers: dict[str, str] | None = None,
                via_map: dict[str, str] | None = None,
                sources_meta: dict[str, dict] | None = None,
                passages: list[dict] | None = None,
                authority_alias: dict[str, str] | None = None,
                ndlaw_base: str | None = _NDLAW_DEFAULT_BASE,
                facts: list[dict] | None = None,
                fact_viewers: dict[str, str] | None = None,
                authorities: list[dict] | None = None,
                link_pdfs: bool = False,
                italic_spans: list[tuple[int, int]] | None = None,
                quote_spans: list[tuple[int, int]] | None = None,
                us_extracts: dict[str, dict] | None = None,
                gov_docs: dict[str, dict] | None = None,
                resume_payload: dict | None = None,
                resume_source=None) -> str:
    """Build the self-contained HTML string."""
    viewers = viewers or {}
    via_map = via_map or {}
    # Build a de-duplicated map of local source HTML keyed by local_path.
    # Each citation references into this map by key, avoiding duplication.
    # Pin/repeat entries carry no file of their own; their parent's path
    # (parent_local_path) keys the same map.
    sources_map: dict[str, str] = {}  # local_path → rendered HTML
    trust_map: dict[str, dict] = {}   # local_path → cite_check.source_trust()
    source_paras: dict[str, set[int]] = {}  # local_path → its [¶N] numbers
    for c in citations:
        for lp, exists in ((c.get("local_path"), c.get("local_exists")),
                           (c.get("parent_local_path"),
                            c.get("parent_local_exists"))):
            if lp and exists and lp not in sources_map:
                md = _read_local_markdown(lp)
                if md:
                    sources_map[lp] = _md_to_html(md)
                    source_paras[lp] = _source_paragraphs(md)
                    trust_map[lp] = _local_trust(lp)

    # Position→paragraph mapping happens on the same preprocessed text the
    # scanner indexed; paragraph numbers are shared with the display split.
    pp_text = _preprocess_like_scanner(opinion_text)
    pp_paragraphs = _split_paragraphs(pp_text)
    us_extracts = us_extracts or {}
    # Citation ends, for finding the stretch of draft a citation supports
    # (from the previous citation to this one).
    cite_ends = sorted(c["position"] + len(c["cite_text"]) for c in citations
                       if isinstance(c.get("position"), int))
    gov_docs = gov_docs or {}
    citations = _expand_pin_lists(citations, pp_text)

    def _quote_window(pos: int) -> tuple[int, int]:
        """The stretch of draft the citation at pos supports."""
        para = next((pp for pp in pp_paragraphs
                     if pp["start"] <= pos < pp["end"]), None)
        prev = max((e for e in cite_ends if e <= pos), default=0)
        return max(prev, para["start"] if para else 0), pos

    def _viewer_href(viewer: str, page: int | None, pos) -> str:
        """An embedded PDF.js viewer opened at page with the draft's
        quotation highlighted there -- or, with no page, searched for."""
        terms = ""
        if isinstance(pos, int):
            terms = _draft_quote_terms(pp_text, *_quote_window(pos))
        parts = []
        if page or not terms:
            parts.append(f"page={page or 1}")
        if terms:
            # With a page, the quotation is highlighted there (no highlight
            # = not on the cited page). Without one, the viewer searches.
            parts.append(("hl=" if page else "search=") + quote(terms))
        return viewer + "#" + "&".join(parts)

    sources_meta = sources_meta or {}
    passages = passages or []
    authority_alias = authority_alias or {}

    # Enrich citation entries
    enriched = []
    for c in citations:
        para_num, occurrence = None, 0
        if isinstance(c.get("position"), int):
            para_num, occurrence = _locate_occurrence(
                pp_paragraphs, pp_text, c["position"], c["cite_text"])
        pin_list = c.get("pin_list")
        if pin_list:
            # Which appearance of the whole list in the paragraph this is.
            pin_list = {**pin_list, "occurrence": _locate_occurrence(
                pp_paragraphs, pp_text, c["cite_position"], pin_list["text"])[1]}
            if pin_list["n"] > 1:
                occurrence = pin_list["occurrence"]
        if para_num is None:
            para = _find_paragraph(paragraphs, c["cite_text"])
            para_num = para["num"] if para else None
        norm = c.get("normalized", c["cite_text"])
        parent_norm = c.get("parent_normalized")
        url = c.get("url") or ""
        # ndlaw metadata: authoritative case name and the court's direct
        # opinion URL, keyed by any citation form of the opinion.
        meta = sources_meta.get(_via_key(norm)) or (
            sources_meta.get(_via_key(parent_norm)) if parent_norm else None) or {}
        case_name = meta.get("case_name")
        if meta.get("url"):
            url = meta["url"]
        # Fallback for ND opinions with local text but no direct URL:
        # derive the ndcourts.gov search URL from the source path
        lp = c.get("local_path") or c.get("parent_local_path")
        if lp and (not url or "?cit1=" in url):
            direct = _nd_direct_url(lp)
            if direct:
                url = direct
        host = urlparse(url).netloc if url else ""
        pinpoint = c.get("pinpoint")
        viewer_path = viewers.get(url) if url else None
        search_term = _pinpoint_search_term(pinpoint) if pinpoint and viewer_path else ""
        has_source = lp is not None and lp in sources_map
        # Anchors for scrolling the embedded source: opinion ¶ markers, or —
        # for page pinpoints like "at 776" — the [*776] star-page marker in
        # the cached markdown (#pg-N locally, #starN on ndlaw.org). A range
        # pin ("¶¶ 7-9", "at 776-77") anchors on its first number.
        para_span = page_span = None
        if c.get("pin_paragraph"):
            para_span = _pin_span(c["pin_paragraph"])
        elif pinpoint and "¶" in pinpoint:
            para_span = _pin_span(pinpoint)
        if para_span is None:
            page_src = c.get("pin_page")
            if not page_src and pinpoint and re.match(r"(?i)at\s+\*?\d", pinpoint):
                page_src = pinpoint
            page_span = _pin_span(page_src)
        pin_anchor = str(para_span[0]) if para_span else None
        page_anchor = str(page_span[0]) if page_span else None
        via = via_map.get(_via_key(norm)) or via_map.get(_via_key(c["cite_text"]))
        if not via and meta.get("via"):
            via = meta["via"]
        # Verification passage (Pass 3B ledger): the exact text the cite
        # check relied on. Shown when no full source text is embedded.
        passage = passage_gap = None
        if not has_source:
            passage, passage_gap = _find_passage(
                passages, parent_norm or norm, para_span, page_span)
        # The draft's quotations, to mark in the embedded text.
        quotes: list[str] = []
        cite_pos = c.get("cite_position", c.get("position"))
        if (has_source or passage) and isinstance(cite_pos, int):
            quotes = _draft_quote_runs(pp_text, *_quote_window(cite_pos))
        # Authority grouping key: the first-occurrence cite this entry
        # ultimately refers to, with dropped parallels folded into their
        # kept primary form.
        authority = parent_norm or norm
        authority = authority_alias.get(authority, authority)
        # ndlaw reading copy. Keyed on the authority (a pin/repeat entry
        # resolves to the cite it refers back to) but carrying THIS entry's
        # pinpoint, so every occurrence opens at its own ¶.
        # A ¶ pin the authority's own text does not contain: no fragment
        # (it would scroll nowhere) and a note in the pane instead. A range
        # whose start exists keeps its fragment and gets the note.
        paras = source_paras.get(lp)
        pin_missing = _missing_pin_note(
            pin_anchor, paras, para_span[1] if para_span else None)
        no_anchor = bool(_missing_pin_note(pin_anchor, paras))
        ndlaw_url = None
        if ndlaw_base and _ndlaw_eligible(c, meta):
            ndlaw_url = _ndlaw_url(authority,
                                   None if no_anchor else pin_anchor,
                                   ndlaw_base, page_anchor=page_anchor)
        # Local-PDF authority (an obscure source dropped as a PDF in the
        # project dir, declared in sources-meta): same viewer treatment as
        # record items, surfaced as its own source-pane mode.
        authority_pdf = meta.get("pdf_viewer") or None
        # Web-source provenance for the URL mode: label the pane with the
        # actual source and badge it official only when the host is the
        # issuing/publishing government entity.
        url_label = url_badge = url_badge_cls = url_badge_title = None
        if url:
            url_label, url_badge, url_badge_cls, url_badge_title = \
                _url_source_info(url)
        # Official-print PDF for U.S. Reports (jetcite official_pdf_url: LOC
        # per-case scan or supremecourt.gov bound volume). With an extract
        # (_build_us_extracts), the pane shows the case's own pages opened at
        # the pin with the draft's quotation highlighted, and the link-out
        # opens the full PDF at the same page.
        official_pdf = None
        pdf_url = c.get("official_pdf_url")
        if pdf_url:
            ex_info = us_extracts.get(_us_authority_key(c))
            viewer = pin_note = None
            if ex_info:
                ex = ex_info["extract"]
                pg = int(page_anchor) if page_anchor else None
                ep = ex.extract_page(pg) if pg else None
                if pg and not ep:
                    pin_note = (
                        f"Page {pg} is not in this case as printed "
                        f"(pp. {ex.first_page}\u2013{ex.last_page})."
                        if not ex.contains(pg) else
                        f"Page {pg} could not be identified in the official "
                        "print (no readable page header); opened at the "
                        "case's first page.")
                pdf_url = ex.source_url_at(pg if ep else None)
                if ex_info.get("viewer"):
                    viewer = _viewer_href(
                        ex_info["viewer"], ep,
                        c.get("cite_position", c.get("position")))
            elif page_anchor and "tile.loc.gov" in pdf_url:
                # No extract (download failed, --local-only): LOC scans start
                # at the case's first page, so page_anchor - first + 1.
                m = re.search(r"\d+\s+U\.S\.\s+(\d+)", parent_norm or norm)
                if m:
                    offset = int(page_anchor) - int(m.group(1)) + 1
                    if offset > 1:
                        pdf_url += f"#page={offset}"
            _pl, _pb, _pc, _pt = _url_source_info(pdf_url)
            if viewer:
                _pt = (f"{_pt} Pages {ex.first_page}\u2013{ex.last_page} of "
                       "the official print, extracted for this review; the "
                       "link opens the full PDF at the cited page.")
            official_pdf = {"url": pdf_url, "label": _pl, "badge": _pb,
                            "badge_cls": _pc or "is-official", "title": _pt,
                            "viewer": viewer, "pin_note": pin_note}
        elif gov_docs.get(_us_authority_key(c)):
            official_pdf = _gov_official_pdf(
                gov_docs[_us_authority_key(c)], c, pinpoint, _viewer_href)
        # Frameable scholarly reading copy for U.S. Const. cites (Avalon
        # Project, Yale) — the default pane; congress.gov stays the official
        # link-out. Pin/repeat entries inherit their parent's sources at scan
        # time, so the field is already present on them.
        avalon_url = c.get("avalon_url")
        enriched.append({
            "ndlaw_url": ndlaw_url,
            "authority_pdf": authority_pdf,
            "cite_text": c["cite_text"],
            "cite_type": c.get("cite_type", ""),
            "normalized": norm,
            "authority": authority,
            "antecedent_name": c.get("antecedent_name"),
            "case_name": case_name,
            "url": url or None,
            "url_label": url_label,
            "url_badge": url_badge,
            "url_badge_cls": url_badge_cls,
            "url_badge_title": url_badge_title,
            "official_pdf": official_pdf,
            "avalon_url": avalon_url,
            "iframe_ok": host in _IFRAME_OK_DOMAINS,
            "para_num": para_num,
            "occurrence": occurrence,
            "position": c.get("position"),
            "is_repeat": bool(c.get("is_repeat")),
            "parent_normalized": parent_norm,
            "pin_warning": c.get("pin_warning") or pin_missing,
            "pin_missing": pin_missing,
            "parallel_cite": c.get("parallel_cite"),
            "parallel_status": c.get("parallel_status"),
            "parallel_detail": c.get("parallel_detail"),
            "search_hint": c.get("search_hint", ""),
            "pinpoint": pinpoint,
            "pin_list": pin_list,
            "pin_anchor": pin_anchor,
            "page_anchor": page_anchor,
            "viewer_path": viewer_path,
            "search_term": search_term,
            "source_key": lp if has_source else None,
            "source_trust": trust_map.get(lp) if has_source else None,
            "passage": passage,
            "passage_gap": passage_gap,
            "quotes": quotes,
            "via": via,
        })
    _assign_short_names(enriched)

    # Factual assertions (Pass 4 facts ledger), appended after the citation
    # entries so they share navigation, statuses, notes, and export.
    facts = facts or []
    fact_viewers = fact_viewers or {}
    n_cites = len(enriched)
    for f in facts:
        position = None
        para_num = None
        occurrence = 0
        dq = f.get("draft_quote") or ""
        pos = _find_quote_position(pp_text, dq)
        if pos is not None:
            position = pos
            para_num, occurrence = _locate_occurrence(
                pp_paragraphs, pp_text, pos, dq)
        if para_num is None:
            m = re.search(r"\d+", f.get("para") or "")
            para_num = int(m.group(0)) if m else None
        srcs = []
        for s in f.get("sources", []):
            href = _source_href(s, fact_viewers, link_pdfs)
            pin = (s.get("raw") or s.get("item") or "source").strip()
            srcs.append({
                "label": (s.get("_label") or pin).strip(),
                "pin": pin,
                "href": href,
                "kind": s.get("_kind") or "pdf",
                "page": s.get("page"),
                "quote": (s.get("quote") or "").strip() or None,
            })
        enriched.append({
            "kind": "fact",
            "cite_text": f["claim"],
            "claim": f["claim"],
            "result": f["result"],
            "result_label": f["result_label"],
            "evidence": f.get("evidence"),
            "support": f.get("support"),
            "support_warning": f.get("support_warning"),
            "note": f["note"],
            "para_display": f.get("para") or "",
            "para_num": para_num,
            "occurrence": occurrence,
            "position": position,
            "draft_quote": dq or None,
            "sources": srcs,
        })

    # Supplied authorities (Pass 3D ledger). These sit with the citations
    # rather than the facts: the reviewer's question is the citation question
    # — does this source say what the draft says it says? — so they share the
    # grouped sidebar, the verify/flag/skip model, and the keybindings.
    for a in (authorities or []):
        position = None
        para_num = None
        occurrence = 0
        dq = a.get("draft_quote") or ""
        pos = _find_quote_position(pp_text, dq)
        if pos is not None:
            position = pos
            para_num, occurrence = _locate_occurrence(
                pp_paragraphs, pp_text, pos, dq)
        if para_num is None:
            m = re.search(r"\d+", a.get("para") or "")
            para_num = int(m.group(0)) if m else None
        srcs = []
        for s in a.get("sources", []):
            href = _source_href(s, fact_viewers, link_pdfs)
            srcs.append({
                "label": (s.get("raw") or s.get("item") or "source").strip(),
                "href": href,
                "kind": s.get("_kind") or "pdf",
                "page": s.get("page"),
                "quote": (s.get("quote") or "").strip() or None,
            })
        enriched.append({
            "kind": "authority",
            # Grouping key and sidebar row label.
            "authority": a["title"],
            "cite_text": a["short"],
            "authority_kind": a["authority_kind"],
            "case_name": a["title"],
            "cite_type": a["authority_kind"],
            "via": a["via"],
            "author": a["author"],
            "volume": a["volume"],
            "year": a["year"],
            "proposition": a["proposition"],
            "result": a["result"],
            "result_label": a["result_label"],
            "note": a["note"],
            "para_display": a.get("para") or "",
            "para_num": para_num,
            "occurrence": occurrence,
            "position": position,
            "draft_quote": dq or None,
            "sources": srcs,
        })

    data_json = json.dumps(enriched, ensure_ascii=False)
    sources_json = json.dumps(sources_map, ensure_ascii=False)
    file_key_json = json.dumps(file_key, ensure_ascii=False)

    # Identity the export carries back out, so an ingested file can be matched
    # to its case and its draft.
    draft_sha = hashlib.sha256(opinion_text.encode("utf-8")).hexdigest()
    meta_json = json.dumps({
        "case_id": file_key,
        "title": title,
        "draft_sha256": draft_sha,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, ensure_ascii=False)

    # Prior marks, re-keyed onto this build. Mapping happens here rather than
    # in the page so it is testable in Python and so the operator sees what
    # could not be carried over.
    resume_state: dict = {}
    if resume_payload:
        restore = _rstate.build_restore(resume_payload, enriched,
                                        draft_sha=draft_sha,
                                        source=resume_source)
        resume_state = restore.state
        print(f"  Resume: {restore.summary()}", file=sys.stderr)
        for d in restore.dropped:
            print(f"    dropped: {d}", file=sys.stderr)
    resume_json = json.dumps(resume_state, ensure_ascii=False)

    js = (_JS
          .replace("__DATA__", data_json)
          .replace("__SOURCES__", sources_json)
          .replace("__META__", meta_json)
          .replace("__RESUME__", resume_json)
          .replace("__FILE_KEY__", file_key_json))
    escaped_title = html.escape(title)
    opinion_html = _opinion_to_html(opinion_text, paragraphs, italic_spans,
                                    quote_spans)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Citation Review — {escaped_title}</title>
<style>
{_CSS}
</style>
</head>
<body>

<header>
  <h1>Citation Review — {escaped_title}</h1>
  <div class="header-meta">
    <span>0 of {len(enriched)} verified</span>
    <div class="progress-bar"><div class="progress-fill"></div></div>
    <span class="counter">1 / {len(enriched)}</span>
  </div>
</header>

<main>
  <div class="sidebar">
    <div class="sidebar-header">Citations ({n_cites})</div>
    <div class="lane-filter"></div>
    <div class="cite-list"></div>
  </div>

  <div class="sidebar-resize" title="Drag to resize · double-click to reset"></div>

  <div class="content">
    <div class="split">
      <div class="pane-draft">
        <div class="pane-hdr">
          <span class="ptitle">Draft</span>
          <span class="ctitle"></span>
        </div>
        <div class="draft-body" id="opinion-body">
          {opinion_html}
        </div>
      </div>

      <div class="resize-handle"></div>

      <div class="pane-src">
        <div class="pane-hdr">
          <span class="src-mode-wrap">
            <button type="button" class="ptitle src-mode">Source</button>
            <span class="src-badge" hidden></span>
          </span>
          <span class="src-name"></span>
          <a class="curl" href="#" target="_blank"></a>
        </div>
        <div class="src-body" style="flex:1;display:flex;flex-direction:column;position:relative;min-height:0;overflow:hidden;">
          <div class="no-url">Select a citation</div>
        </div>
      </div>
    </div>

    <div class="action-bar">
      <div class="actions">
        <button class="btn v-btn"><span class="kbd">v</span> Verified</button>
        <button class="btn f-btn"><span class="kbd">f</span> Flag</button>
        <button class="btn s-btn"><span class="kbd">s</span> Skip</button>
        <button class="btn" onclick="exportReviewState()" style="margin-left:12px;"
                title="Save the review as a file, then put it in the case folder">
          Save review
        </button>
        <button class="btn" onclick="copyReviewState()"
                title="Copy the review to the clipboard to paste back">
          Copy
        </button>
        <span id="save-status" class="save-status"></span>
      </div>
      <input type="text" class="notes-input" id="notes-input"
             placeholder="Notes for this citation..." />
      <div class="shortcuts">
        <span><span class="kbd">j</span>/<span class="kbd">&darr;</span> next</span>
        <span><span class="kbd">k</span>/<span class="kbd">&uarr;</span> prev</span>
        <span><span class="kbd">n</span> notes</span>
        <span id="auto-advance-indicator" class="auto-advance-on"></span>
        <span><span class="kbd">?</span> help</span>
      </div>
    </div>
  </div>
</main>

<div class="help-overlay">
  <div class="help-box">
    <h2>Keyboard Shortcuts</h2>
    <div class="row"><span class="k">j / &darr;</span> Next citation (next evidence cell first, in a table)</div>
    <div class="row"><span class="k">k / &uarr;</span> Previous citation (previous evidence cell first)</div>
    <div class="row"><span class="k">v</span> Toggle verified</div>
    <div class="row"><span class="k">f</span> Toggle flagged</div>
    <div class="row"><span class="k">s</span> Toggle skipped</div>
    <div class="row"><span class="k">Space / Enter</span> Verify + advance</div>
    <div class="row"><span class="k">a</span> Toggle auto-advance</div>
    <div class="row"><span class="k">h</span> Show local source</div>
    <div class="row"><span class="k">l</span> Show web source</div>
    <div class="row"><span class="k">n</span> Focus notes</div>
    <div class="row"><span class="k">Esc</span> Blur notes / close help</div>
    <div class="row"><span class="k">?</span> Toggle this help</div>
  </div>
</div>

<script>
{js}
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    # A Windows console (cp1252) cannot encode "\u2192" and similar marks;
    # print a replacement character rather than die partway through a run.
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(
        description="Generate citation review HTML from an opinion and its citations."
    )
    parser.add_argument("--opinion", "-o", required=True,
                        help="Path to opinion markdown file")
    parser.add_argument("--docx",
                        help="Original .docx the opinion markdown was "
                        "extracted from. Used solely to recover italics "
                        "(case names, Id., signals, added emphasis) for the "
                        "draft pane; no effect on citation scanning.")
    parser.add_argument("--cite-json", "-c",
                        help="Path to pre-generated cite_check.py JSON "
                             "(if omitted, runs cite_check internally)")
    parser.add_argument("--sources-dir",
                        help="This run's sources directory (e.g. "
                             "<TMPDIR>/sources): authority text that "
                             "ndlaw_export.py wrote there is embedded, and "
                             "missing case text is fetched into it. Omit to "
                             "embed no fetched text.")
    parser.add_argument("--output", default="cite-review.html",
                        help="Output HTML file path (default: cite-review.html)")
    parser.add_argument("--title", "-t", default="",
                        help="Document title for the header")
    parser.add_argument("--local-only", action="store_true",
                        help="Skip web downloads; embed only what --sources-dir "
                             "already holds")
    parser.add_argument("--via-json",
                        help="Path to a JSON object mapping a citation "
                             "(normalized or as-written) to the tier that "
                             "verified it (ndlaw / CourtListener / "
                             "local / web / not found), from Pass 3B. Renders "
                             "a per-citation 'via' provenance badge.")
    parser.add_argument("--sources-meta",
                        help="Path to ndlaw_export.py metadata JSON mapping "
                             "a citation to case_name / direct opinion url / "
                             "url_source / via. Supplies the court's direct "
                             "PDF URL and authoritative captions.")
    parser.add_argument("--passages-json",
                        help="Path to a Pass 3B passages ledger: JSON array "
                             "of {cite, paragraph|page, text} objects holding "
                             "the exact text each pinpoint verification "
                             "relied on. Shown in the source pane when no "
                             "full text is embedded for the citation.")
    parser.add_argument("--facts-json",
                        help="Path to the Pass 4 facts ledger: JSON array of "
                             "{para, claim, draft_quote, result, note, "
                             "sources:[{raw, item, file, page, para_pin, "
                             "quote}]} objects. Adds a factual-assertion "
                             "review section with the cited record/brief "
                             "PDFs embedded at the cited spot.")
    parser.add_argument("--authorities-json",
                        help="Path to a supplied-authorities ledger (Pass 3D): "
                             "JSON array of {title, short, kind, author, "
                             "volume, year, para, draft_quote, proposition, "
                             "result, note, via, sources:[{raw, file, page, "
                             "quote}]}. For sources the citation parser "
                             "cannot recognize -- convention journals, "
                             "treatises, archival material -- whose copies "
                             "live in the project directory. They review "
                             "alongside the citations, not the facts.")
    parser.add_argument("--record-dir",
                        help="Directory of district-court record item PDFs "
                             "named 'R<N> - <Type> <Title>.pdf'. Used to "
                             "resolve record cites like 'R243' from the "
                             "facts ledger.")
    parser.add_argument("--case-manifest",
                        help="Path to a case manifest JSON (array of "
                             "{docketId, filename, ...}) mapping docket "
                             "numbers and brief names to PDF files in the "
                             "manifest's directory.")
    parser.add_argument("--case-dir",
                        help="Project directory holding the case PDFs and "
                             "manifest.json (default: the opinion file's "
                             "directory). Pass this when the opinion "
                             "markdown lives in a temp dir.")
    parser.add_argument("--pdfjs-cdn", default=None, metavar="URL",
                        help="Base URL for pdf.min.mjs / pdf.worker.min.mjs "
                             "(default cdnjs; or $JETREDLINE_PDFJS_CDN). Use a "
                             "reachable mirror where cdnjs is blocked — the "
                             "embedded viewers cannot load a local copy, "
                             "because an ES module imported from file:// is "
                             "CORS-blocked.")
    parser.add_argument("--link-pdfs", action="store_true",
                        help="Reference record/authority PDFs via native "
                             "iframes (relative file links + #page=N) "
                             "instead of embedding base64 PDF.js viewer "
                             "sidecars. Zero-copy, but no quote "
                             "highlighting and page landing depends on the "
                             "browser's built-in PDF viewer.")
    parser.add_argument("--asset-budget", type=int, metavar="BYTES",
                        help="Cap on total source bytes embedded as PDF.js "
                             "sidecars (base64 inflates each by about a "
                             "third). Files are embedded smallest-first; "
                             "anything over the cap degrades to a relative "
                             "link, and the degradation is reported on "
                             "stderr. No cap by default. Moot with "
                             "--link-pdfs, which embeds nothing.")
    parser.add_argument("--no-fact-sources", action="store_true",
                        help="Render the Facts lane text-only on purpose: "
                             "skip resolving fact-ledger source refs to PDFs "
                             "and suppress the unresolved-source errors. "
                             "Without it, a facts ledger that cites record "
                             "items while --record-dir is absent, or one "
                             "where fewer than 20%% of refs resolve, is an "
                             "error (not a note).")
    parser.add_argument("--bundle", metavar="ZIP",
                        help="Also write the HTML and its <stem>_pdfs/ "
                             "sidecar into one zip archive at this path, for "
                             "delivery as a single file. Relative links "
                             "inside the page are preserved; unzip and open "
                             "the HTML.")
    parser.add_argument("--ndlaw-base", default=_NDLAW_DEFAULT_BASE,
                        help="Base URL of the ndlaw citation site used for the "
                             "reading-copy pane (default: %(default)s). Point "
                             "at a local instance to test unreleased corpus "
                             "changes.")
    parser.add_argument("--resume-state", metavar="PATH_OR_AUTO",
                        help="Restore marks from a previously exported "
                             "cite-review-state JSON. Pass 'auto' to use the "
                             "newest matching export in --case-dir (or the "
                             "opinion's directory).")
    parser.add_argument("--no-parallel-check", action="store_true",
                        help="Skip the parallel-citation consistency check; "
                             "collapse by reporter type alone (pre-4.22 "
                             "behavior). Groups render as unchecked.")
    parser.add_argument("--ndlaw-db",
                        help="ndlaw opinions.db for the parallel check "
                             "(or NDLAW_DB env). Falls back to NDLAW_URL.")
    parser.add_argument("--no-ndlaw", action="store_true",
                        help="Do not embed ndlaw reading copies; official "
                             "sources and fetched text only.")
    args = parser.parse_args()

    global _PDFJS_CDN_OVERRIDE
    _PDFJS_CDN_OVERRIDE = args.pdfjs_cdn

    opinion_path = Path(args.opinion).expanduser()
    if not opinion_path.exists():
        print(f"Error: opinion file not found: {opinion_path}", file=sys.stderr)
        sys.exit(1)

    cite_json_path = Path(args.cite_json).expanduser() if args.cite_json else None
    if args.sources_dir:
        args.sources_dir = str(Path(args.sources_dir).expanduser().resolve())
    citations = _load_citations(opinion_path, cite_json_path, args.sources_dir,
                                local_only=args.local_only)

    via_map: dict[str, str] = {}
    if args.via_json:
        try:
            raw = json.loads(Path(args.via_json).expanduser().read_text(encoding="utf-8"))
            via_map = {_via_key(k): v for k, v in raw.items() if v}
        except (OSError, ValueError) as e:
            print(f"Warning: could not read --via-json ({e}); "
                  "rendering without via badges.", file=sys.stderr)

    sources_meta: dict[str, dict] = {}
    if args.sources_meta:
        try:
            raw = json.loads(Path(args.sources_meta).expanduser().read_text(encoding="utf-8"))
            sources_meta = {_via_key(k): v for k, v in raw.items()
                            if isinstance(v, dict)}
        except (OSError, ValueError) as e:
            print(f"Warning: could not read --sources-meta ({e}); "
                  "rendering without ndlaw metadata.", file=sys.stderr)

    passages: list[dict] = []
    if args.passages_json:
        try:
            raw = json.loads(Path(args.passages_json).expanduser().read_text(encoding="utf-8"))
            passages = [p for p in raw if isinstance(p, dict) and p.get("text")]
        except (OSError, ValueError, TypeError) as e:
            print(f"Warning: could not read --passages-json ({e}); "
                  "rendering without verification passages.", file=sys.stderr)

    facts: list[dict] = []
    if args.facts_json:
        try:
            facts = _load_facts(Path(args.facts_json).expanduser())
        except (OSError, ValueError) as e:
            print(f"Warning: could not read --facts-json ({e}); "
                  "rendering without factual assertions.", file=sys.stderr)
    under = [f for f in facts if f.get("support_warning")]
    if under:
        print(f"  Warning: {len(under)} verified fact(s) are under-supported "
              "(badged on the page):", file=sys.stderr)
        for f in under:
            print(f"    ¶ {f['para'] or '?'}: {f['claim'][:70]} -- "
                  f"{f['support_warning']}", file=sys.stderr)

    authorities: list[dict] = []
    if args.authorities_json:
        try:
            authorities = _load_authorities(
                Path(args.authorities_json).expanduser())
        except (OSError, ValueError) as e:
            print(f"Warning: could not read --authorities-json ({e}); "
                  "rendering without supplied authorities.", file=sys.stderr)

    if not citations:
        print("No citations found.", file=sys.stderr)
        sys.exit(1)

    # Parallel-cite consistency. Runs before the collapse because the
    # verdict decides whether a group may be collapsed at all: a contradicted
    # pairing keeps every member as its own review row.
    parallel_verdicts: dict = {}
    if not args.no_parallel_check:
        try:
            resolvers = _pcheck.default_resolvers(
                local_only=args.local_only, nd_db=args.ndlaw_db)
            if resolvers:
                print("Checking parallel citations...", file=sys.stderr)
                parallel_verdicts = _pcheck.check_citations(
                    citations, resolvers, verbose=True)
                flagged = {id(v) for v in parallel_verdicts.values()
                           if v.blocks_collapse}
                if flagged:
                    print(f"  {len(flagged)} parallel group(s) flagged for "
                          "review", file=sys.stderr)
            else:
                print("No parallel-cite resolver available; groups render "
                      "as unchecked.", file=sys.stderr)
        except Exception as e:
            # Never let a source outage block the review page.
            print(f"  Warning: parallel check failed ({e}); "
                  "groups render as unchecked.", file=sys.stderr)
            parallel_verdicts = {}

    citations, authority_alias = _dedup_parallel_citations(
        citations, parallel_verdicts)

    text = opinion_path.read_text(encoding="utf-8")
    paragraphs = _split_paragraphs(text)

    # Prior review marks. 'auto' looks in the shared case folder the reviewer
    # saved into; an explicit path wins. A bad file is reported and skipped —
    # it must never stop the page being built.
    resume_payload = None
    resume_source = None
    if args.resume_state:
        if args.resume_state.lower() == "auto":
            search_dir = Path(args.case_dir).expanduser() if args.case_dir \
                else opinion_path.parent
            resume_source = _rstate.find_latest(search_dir, opinion_path.stem)
            if resume_source is None:
                print(f"  Resume: no {_rstate.FILENAME_GLOB} in {search_dir}",
                      file=sys.stderr)
        else:
            resume_source = Path(args.resume_state).expanduser()
        if resume_source is not None:
            try:
                resume_payload = _rstate.load(resume_source)
                print(f"  Resume: reading {resume_source}", file=sys.stderr)
            except _rstate.StateFileError as e:
                print(f"  Warning: {e}; starting a fresh review.",
                      file=sys.stderr)
                resume_payload = None


    title = args.title or opinion_path.stem
    file_key = opinion_path.stem
    out = Path(args.output)

    # Resolve fact-ledger source refs and local-PDF authorities to files on
    # disk, then build embeddable viewers for each unique PDF (base64 PDF.js
    # sidecars by default; relative file links with --link-pdfs).
    base_dir = (Path(args.case_dir).expanduser().resolve()
                if args.case_dir else opinion_path.parent.resolve())
    record_dir = (Path(args.record_dir).expanduser().resolve()
                  if args.record_dir else None)
    manifest_dir = base_dir
    manifest: list[dict] = []
    if args.case_manifest:
        mp = Path(args.case_manifest).expanduser().resolve()
        manifest = _load_manifest(mp)
        manifest_dir = mp.parent
    else:
        # Auto-discover. The case dir is the documented home, but jetmemo's
        # downloader writes manifest.json beside the PDFs it fetched — i.e.
        # into a briefs/ (or similar) subdirectory — so search one level down
        # as well. Filenames in a manifest resolve against its own directory,
        # so picking up a nested one is safe.
        for candidate in _candidate_manifests(base_dir):
            loaded = _load_manifest(candidate)
            if loaded:
                manifest = loaded
                manifest_dir = candidate.parent
                if candidate.parent != base_dir:
                    print(f"  Using manifest: "
                          f"{candidate.relative_to(base_dir)}", file=sys.stderr)
                break

    fact_pdfs: list[Path] = []
    # Transcripts and recordings get their own viewer, keyed by path, with
    # the record items whose refs cite each one (to find the recordings).
    av_sources: dict[str, set[str]] = {}

    def _take(s: dict, p: Path) -> None:
        s["_resolved_path"] = str(p.resolve())
        kind = _media.source_kind(p) or "pdf"
        s["_kind"] = kind
        if kind == "pdf":
            fact_pdfs.append(p)
        else:
            items = av_sources.setdefault(s["_resolved_path"], set())
            it = _media.source_item(s)
            if it:
                items.add(it)

    unresolved = 0
    total_refs = sum(len(f["sources"]) for f in facts)
    record_refs = [s for f in facts for s in f["sources"] if _is_record_ref(s)]
    if args.no_fact_sources:
        if total_refs:
            print(f"  Facts lane: --no-fact-sources; {total_refs} source "
                  "ref(s) rendered text-only by request.", file=sys.stderr)
    else:
        # Guaranteed-failure precondition: record-item refs with no record
        # dir cannot resolve, every one of them. Refuse rather than emit a
        # page where every fact reads "source PDF not found".
        if record_refs and record_dir is None:
            items = []
            for s in record_refs:
                lbl = (s.get("item") or s.get("raw") or "").split(",")[0]
                if lbl not in items:
                    items.append(lbl)
            shown = ", ".join(items[:6]) + (" ..." if len(items) > 6 else "")
            print(f"ERROR: facts.json contains {len(record_refs)} "
                  f"record-item source ref(s) ({shown}) but --record-dir "
                  "was not supplied. Every one of them would render as "
                  "'No PDF supplied'.\n       Pass --record-dir <dir>, or "
                  "pass --no-fact-sources to render the Facts lane "
                  "text-only on purpose.", file=sys.stderr)
            return 1
        for f in facts:
            for s in f["sources"]:
                p = _resolve_fact_source(s, record_dir, manifest, base_dir,
                                         manifest_dir)
                if p:
                    _take(s, p)
                else:
                    unresolved += 1
    auth_unresolved = 0
    for a in authorities:
        for s in a["sources"]:
            p = _resolve_fact_source(s, record_dir, manifest, base_dir,
                                     manifest_dir)
            if p:
                _take(s, p)
            else:
                auth_unresolved += 1
    if total_refs and not args.no_fact_sources:
        resolved = total_refs - unresolved
        pct = 100 * resolved / total_refs
        line = (f"Fact sources: {resolved} of {total_refs} resolved "
                f"({pct:.0f}%)")
        if pct < 20:
            print(f"ERROR: {line}. Fewer than one in five fact source refs "
                  "found a PDF -- check --record-dir / --case-dir / the "
                  "manifest, or pass --no-fact-sources to render the Facts "
                  "lane text-only on purpose.", file=sys.stderr)
            return 1
        level = "Warning" if pct < 80 else "Note"
        print(f"  {level}: {line}"
              + ("; unresolved refs show the ledger quote only."
                 if unresolved else "."), file=sys.stderr)
    if auth_unresolved:
        print(f"  Note: {auth_unresolved} supplied-authority source(s) did "
              "not resolve to a PDF; shown as text-only.", file=sys.stderr)

    for meta in sources_meta.values():
        pdf = meta.get("pdf")
        if not pdf:
            continue
        p = Path(pdf).expanduser()
        if not p.is_absolute():
            p = base_dir / p
        if p.exists():
            meta["_pdf_path"] = str(p.resolve())
            fact_pdfs.append(p)
        else:
            print(f"  Warning: sources-meta pdf not found: {pdf}",
                  file=sys.stderr)

    fact_viewers = (_generate_local_pdf_viewers(fact_pdfs, out,
                                                link_pdfs=args.link_pdfs,
                                                asset_budget=args.asset_budget)
                    if fact_pdfs else {})
    fact_viewers.update(_media.generate_av_viewers(
        av_sources, out, search_dirs=[record_dir, base_dir]))

    for meta in sources_meta.values():
        pp = meta.pop("_pdf_path", None)
        if pp and pp in fact_viewers:
            base_url = fact_viewers[pp]
            if args.link_pdfs:
                page = meta.get("page")
                href = base_url + (f"#page={page}"
                                   if isinstance(page, int) and page > 0
                                   else "")
            else:
                href = base_url + _fact_source_hash(
                    {"page": meta.get("page"), "quote": meta.get("quote")})
            meta["pdf_viewer"] = {"href": href, "external": base_url,
                                  "label": Path(pp).name}

    # U.S. Reports: the case's official pages, extracted and embedded.
    us_extracts = ({} if args.local_only else
                   _build_us_extracts(citations, out,
                                      link_pdfs=args.link_pdfs))
    # govinfo: Pub. L., Stat. and Fed. Reg. PDFs, downloaded and embedded.
    gov_docs = ({} if args.local_only else
                _build_gov_docs(citations, out, link_pdfs=args.link_pdfs))

    # Download opinion PDFs and generate local PDF.js viewers for pinpoint search
    viewers = _generate_pdfjs_viewers(
        [{"url": c.get("url"), "pinpoint": c.get("pinpoint"),
          "normalized": c.get("normalized", ""),
          "local_path": c.get("local_path"),
          "local_exists": c.get("local_exists")}
         for c in citations],
        out,
        local_only=args.local_only,
    )

    italic_spans: list[tuple[int, int]] = []
    quote_spans: list[tuple[int, int]] = []
    if args.docx:
        docx_path = Path(args.docx).expanduser()
        if docx_path.exists():
            italic_spans, quote_spans = _format_spans_from_docx(docx_path, text)
            if italic_spans or quote_spans:
                print(f"  Formatting recovered from {docx_path.name}: "
                      f"{len(italic_spans)} italic span(s), "
                      f"{len(quote_spans)} block quote(s)", file=sys.stderr)
        else:
            print(f"Warning: --docx not found: {docx_path}; "
                  "rendering plain.", file=sys.stderr)

    html_str = _build_html(title, citations, paragraphs, file_key, text, viewers,
                           via_map=via_map, sources_meta=sources_meta,
                           resume_payload=resume_payload,
                           resume_source=resume_source,
                           passages=passages, authority_alias=authority_alias,
                           ndlaw_base=None if args.no_ndlaw else args.ndlaw_base,
                           facts=facts, fact_viewers=fact_viewers,
                           authorities=authorities,
                           link_pdfs=args.link_pdfs, italic_spans=italic_spans,
                           quote_spans=quote_spans,
                           us_extracts=us_extracts, gov_docs=gov_docs)

    out.write_text(html_str, encoding="utf-8")
    n_viewers = (len(viewers) + len(fact_viewers)
                 + sum(1 for i in us_extracts.values() if i.get("viewer"))
                 + sum(1 for i in gov_docs.values() if i.get("viewer")))
    extra = f", {n_viewers} PDF viewer(s)" if n_viewers else ""
    fact_note = f", {len(facts)} factual assertion(s)" if facts else ""
    auth_note = (f", {len(authorities)} supplied authorit"
                 f"{'y' if len(authorities) == 1 else 'ies'}"
                 if authorities else "")
    n_more = sum(len(c["pins"]) - 1 for c in citations if c.get("pins"))
    pin_note = f" + {n_more} further pinpoint(s) in lists" if n_more else ""
    print(f"Wrote {out} ({len(citations)} citations{pin_note}{auth_note}"
          f"{fact_note}{extra})")
    pdf_dir = out.parent / (out.stem + "_pdfs")
    sidecar_files = (sorted(pdf_dir.glob("*.html")) if pdf_dir.is_dir()
                     else [])
    if sidecar_files:
        size = sum(f.stat().st_size for f in sidecar_files)
        print(f"  Sidecar: {pdf_dir} ({len(sidecar_files)} files, "
              f"{size / 1e6:.1f} MB) -- must accompany the HTML"
              + ("" if args.bundle else "; use --bundle <zip> to ship one "
                 "file"))
    if args.bundle:
        bundle = Path(args.bundle).expanduser()
        _write_bundle(bundle, out, sidecar_files)
        print(f"  Bundle: {bundle} ({bundle.stat().st_size / 1e6:.1f} MB)")
    return 0


def _write_bundle(bundle: Path, html: Path, sidecar_files: list[Path]) -> None:
    """Zip the review page and its sidecar viewers, preserving the relative
    layout (<stem>.html beside <stem>_pdfs/) the page's links depend on."""
    import zipfile
    bundle.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(html, html.name)
        for f in sidecar_files:
            zf.write(f, f"{f.parent.name}/{f.name}")


if __name__ == "__main__":
    sys.exit(main())
