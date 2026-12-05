#!/usr/bin/env python3
"""Render a JetRedline ``-ANALYSIS.md`` report as a readable HTML page.

The analysis report is a triage document: eight or more tables whose value is
concentrated in a handful of rows (the discrepancies, the unaddressed
arguments, the citations not found, the authorities with no copy in the case
file).  In markdown those rows are buried.  This renderer surfaces them.

What it adds over a generic markdown viewer:

  - a triage banner and a sticky table of contents, each carrying per-section
    counts of flagged rows;
  - status badges on the report's three status vocabularies, keyed on *column
    header names* rather than section titles (headings drift, column names
    do not), colorblind-safe and never color-alone;
  - per-table filtering and a "problems only" toggle;
  - every citation as a link: North Dakota authority to ndlaw.org, anything
    else to its official source (see ``CiteLinker``);
  - a print stylesheet, so print-to-PDF produces a clean chambers document.

Markdown is the source of truth; this is a terminal render step.  Run it
*after* ``provenance.py`` stamps the report, or the footer and the subagent
token table will be missing from the page.

Usage:
    $VENV_PYTHON analysis_to_html.py <stem>-ANALYSIS.md [-o out.html]
                                     [--cite-review PATH] [--title TEXT] [--check]

Writes ``<stem>-ANALYSIS.html`` beside the input unless ``-o`` says otherwise.
``--check`` additionally verifies that every non-blank source line's text
survived into the page and fails (exit 3) if any did not.

The renderer itself is standard library only, makes no network request, and
writes a single self-contained file.  Citation links come from the bundled
jetcite, whose imports need the skill's venv: run this with ``$VENV_PYTHON``.
Under an interpreter that cannot import jetcite the page still renders, with
its citations unlinked and a warning on stderr.
"""

import argparse
import html
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import quote

# ---------------------------------------------------------------------------
# Inline markdown
# ---------------------------------------------------------------------------

# Code spans and links are pulled out whole before any emphasis pass so that
# a URL containing "*" or "_" can't be mangled into <em>.
# One level of balanced parens in the URL: Wikipedia-style targets and
# ndcourts query strings both carry them.
_URL_PAT = r"(?:[^()\s]|\([^()\s]*\))+"
_TOKEN_RE = re.compile(r"`[^`]+`|\[[^\]]*\]\(" + _URL_PAT + r"\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\((" + _URL_PAT + r")\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)([^*]+?)\*(?!\*)")

_SAFE_SCHEMES = ("http://", "https://", "mailto:")


def _safe_url(url: str) -> str | None:
    """Return the URL if it is safe to emit as an href, else None.

    Anything with a scheme we don't recognize (``javascript:`` above all) is
    rejected; the link then renders as plain text rather than disappearing.
    """
    u = url.strip()
    if not u:
        return None
    low = u.lower()
    if low.startswith(_SAFE_SCHEMES) or u.startswith("#"):
        return u
    if ":" in u.split("/")[0]:
        return None          # some other scheme — refuse
    return u                 # relative path (a sibling file, e.g. the PDF)


def _emphasis(escaped: str) -> str:
    """Apply bold/italic to already-escaped text."""
    out = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    return _ITALIC_RE.sub(r"<em>\1</em>", out)


_STARS_RE = re.compile(r"(\*+)")


def render_inline(text: str, linker: "CiteLinker | None" = None,
                  antecedent: str | None = None) -> str:
    """Render one line of inline markdown to HTML.

    Code spans and links are stashed behind sentinels before the emphasis
    pass, so ``**`Id. At`**`` bolds correctly and a URL containing "*" can't
    be mangled into <em>.

    With a ``linker``, every citation it finds outside a code span or an
    existing link becomes a link too; ``antecedent`` is passed through to
    ``CiteLinker.spans``.
    """
    stash: list[str] = []

    def _put(rendered: str) -> str:
        stash.append(rendered)
        return f"\x00{len(stash) - 1}\x00"

    def _token(tok: str) -> str:
        if tok.startswith("`"):
            return _put("<code>" + html.escape(tok[1:-1]) + "</code>")
        lm = _LINK_RE.fullmatch(tok)
        label = _emphasis(html.escape(lm.group(1)))
        url = _safe_url(lm.group(2))
        return _put(
            f'<a href="{html.escape(url, quote=True)}" rel="noopener">'
            f"{label}</a>" if url else label)

    def _cite(raw: str, url: str) -> str:
        # Emphasis markers inside the citation ("*Id.* ¶ 18") stay in the
        # staged text, where the emphasis pass pairs them as it would have;
        # the text between them is what gets wrapped.
        attrs = (f'class="cite" href="{html.escape(url, quote=True)}" '
                 f'rel="noopener" title="{html.escape(_host(url), quote=True)}"')
        return "".join(
            part if i % 2 or not part.strip()
            else _put(f"<a {attrs}>{html.escape(part)}</a>")
            for i, part in enumerate(_STARS_RE.split(raw)))

    spans = [(m.start(), m.end(), None) for m in _TOKEN_RE.finditer(text)]
    if linker is not None:
        tokens = list(spans)
        for start, end, url in linker.spans(text, antecedent):
            if not any(start < te and ts < end for ts, te, _ in tokens):
                spans.append((start, end, url))
                linker.record(url)
        spans.sort()

    pieces: list[str] = []
    cur = 0
    for start, end, url in spans:
        pieces.append(text[cur:start])
        seg = text[start:end]
        pieces.append(_token(seg) if url is None else _cite(seg, url))
        cur = end
    pieces.append(text[cur:])

    out = _emphasis(html.escape("".join(pieces)))
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], out)


def _host(url: str) -> str:
    """The site a link opens, for its tooltip: 'ndlaw.org'."""
    m = re.match(r"https?://(?:www\.)?([^/?#]+)", url)
    return m.group(1) if m else url


def _plain(text: str) -> str:
    """Strip inline markdown to bare text (for status matching and slugs)."""
    t = _LINK_RE.sub(r"\1", text)
    t = t.replace("`", "").replace("**", "").replace("*", "")
    return t.strip()


# ---------------------------------------------------------------------------
# Citation links
# ---------------------------------------------------------------------------

_NDLAW = "https://ndlaw.org/cite/"
# A reporter short form with no antecedent beside it ("510 N.W.2d at 616") is
# matched to a full citation in the same volume only when the pinned page
# falls within this many pages of that opinion's first page.
_MAX_OPINION_PAGES = 150
_PAGE_PIN_RE = re.compile(r"(?:at\s+)?(\d+(?:\s*[-–]\s*\d+)?)")
_ID_RE = re.compile(r"\b[Ii]d\.")


def _load_jetcite():
    """The bundled jetcite's ``scan_text``; ImportError when it (or one of
    its dependencies) is not importable under this interpreter."""
    lib = Path(__file__).resolve().parent / "lib"
    if lib.is_dir() and str(lib) not in sys.path:
        sys.path.insert(0, str(lib))
    from jetcite import scan_text
    return scan_text


def _with_page(ndlaw_url: str, pin: str | None) -> str:
    """An ndlaw.org authority link carried to a page pinpoint, in the
    resolver's own grammar: '.../510 N.W.2d 612' + '616' or 'at 616'."""
    m = _PAGE_PIN_RE.fullmatch((pin or "").strip())
    if not m:
        return ndlaw_url
    return ndlaw_url + quote(", " + re.sub(r"\s+", "", m.group(1)), safe=",")


class CiteLinker:
    """Finds the citations in a run of report text and the link each opens.

    North Dakota opinions, N.D.C.C., N.D.A.C., and court rules open at
    ndlaw.org.  The N.D. Constitution, session laws, and every other
    jurisdiction's authority open at the official source jetcite names for
    them (its ``prefer="ndlaw"`` rule).  Nothing is fetched: a link is built
    from the citation's text alone, so a miscited authority gets a link that
    leads nowhere or to the wrong page, exactly as the citation does.

    Each paragraph, list item, and table cell is scanned on its own, so a
    short form resolves only against a full citation in the same run of text.
    The report's order is not the draft's, and an "Id." resolved against the
    row above it would be a guess; one with no antecedent beside it is left
    unlinked.  Three things reach past the run of text, because they are
    facts about an authority and not about reading order:

      - a North Western Reporter cite shown anywhere in the report to be a
        North Dakota opinion (a parallel ND cite, a "(N.D. 1994)"
        parenthetical) links to ndlaw.org everywhere;
      - a reporter short form standing alone ("510 N.W.2d at 616") links to
        the full citation in the report whose volume it names and whose
        pages it falls in;
      - a short form in a table's Citation column resolves against the
        authority its own row names in the Source Link column.
    """

    def __init__(self, md_text: str, scan=None):
        self._scan = scan or _load_jetcite()
        self.linked = 0          # citations rendered as links
        self.ndlaw = 0           # ... of which to ndlaw.org
        self.unlinked = 0        # citations recognized but left as text
        self.errors = 0          # scans that raised
        self._cache: dict[tuple[str, str | None],
                          tuple[list[tuple[int, int, str]], int]] = {}
        # The link naming each full citation's authority (no pinpoint).
        self._authority: dict[str, str] = {}
        for c in self._run(md_text):
            if c.is_pin_cite:
                continue
            url = self._authority_url(c)
            if url and (c.normalized not in self._authority
                        or url.startswith(_NDLAW)):
                self._authority[c.normalized] = url

    def _run(self, text: str) -> list:
        try:
            return self._scan(text, resolve=False, include_pin_cites=True,
                              include_occurrences=True, prefer="ndlaw")
        except Exception:
            # The renderer never drops content; a scanner fault costs the
            # links in one run of text and is reported, not raised.
            self.errors += 1
            return []

    @staticmethod
    def _authority_url(c) -> str | None:
        url = c.link_url
        if url and url.startswith(_NDLAW):
            return next((s.url for s in c.sources if s.name == "ndlaw"), url)
        return url

    def _orphan_pin(self, c) -> str | None:
        """The link for a short form with no antecedent in its own text."""
        comp = c.components or {}
        m = re.match(r"\d+", c.pin_page or "")
        if comp.get("shape") != "reporter_pin" or not m:
            return None
        page = int(m.group(0))
        prefix = f"{comp.get('volume')} {comp.get('reporter')} "
        best: tuple[int, str] | None = None
        for norm, url in self._authority.items():
            first = norm[len(prefix):]
            if not (norm.startswith(prefix) and first.isdigit()):
                continue
            first_page = int(first)
            if (first_page <= page <= first_page + _MAX_OPINION_PAGES
                    and (best is None or first_page > best[0])):
                best = (first_page, url)
        if best is None:
            return None
        url = best[1]
        return _with_page(url, c.pin_page) if url.startswith(_NDLAW) else url

    def _url(self, c) -> str | None:
        if c.is_pin_cite and c.parent_normalized is None:
            return self._orphan_pin(c)
        url = c.link_url
        if url and not url.startswith(_NDLAW):
            known = self._authority.get(c.parent_normalized or c.normalized, "")
            if known.startswith(_NDLAW):
                return _with_page(
                    known, c.pin_page if c.is_pin_cite else c.pinpoint)
        if not url or not url.lower().startswith(("http://", "https://")):
            return None
        return url

    def _resolve(self, text: str, offset: int = 0
                 ) -> tuple[list[tuple[int, int, str]], int]:
        """The links for the citations of ``text[offset:]``, positions counted
        from ``offset``, and how many citations there got none."""
        out: list[tuple[int, int, str]] = []
        missed, cur = 0, offset
        for c in sorted(self._run(text), key=lambda c: c.position):
            raw = c.raw_text
            if not raw:
                continue
            # Positions index jetcite's preprocessed text, which is this text
            # unless it carried page furniture; find the citation again when
            # they disagree.
            start = c.position
            if text[start:start + len(raw)] != raw:
                start = text.find(raw, cur)
            if start < cur:
                continue
            url = self._url(c)
            if url is None:
                missed += 1
                continue
            out.append((start - offset, start + len(raw) - offset, url))
            cur = start + len(raw)
        return out, missed

    def _names(self, text: str) -> set[str]:
        return {c.normalized for c in self._run(text) if not c.is_pin_cite}

    def spans(self, text: str, antecedent: str | None = None
              ) -> list[tuple[int, int, str]]:
        """``(start, end, url)`` for each citation in ``text``: in order,
        never overlapping.

        ``antecedent`` is a full citation the text's surroundings name as its
        subject (a table row's Source Link label).  A short form that finds
        no antecedent in ``text`` resolves against it, unless ``text`` cites
        that same authority in full, where "Id." more likely means another.
        """
        if not (any(ch.isdigit() for ch in text) or _ID_RE.search(text)):
            return []
        key = (text, antecedent)
        hit = self._cache.get(key)
        if hit is None:
            hit = self._resolve(text)
            # A bare "Id." with nothing before it is not reported at all, so
            # look for one as well as for a short form reported unresolved.
            if antecedent and (hit[1] or _ID_RE.search(text)):
                named = self._names(antecedent)
                if len(named) == 1 and not named & self._names(text):
                    lead = antecedent.strip() + ". "
                    alt = self._resolve(lead + text, len(lead))
                    if len(alt[0]) > len(hit[0]):
                        hit = alt
            self._cache[key] = hit
        self.unlinked += hit[1]
        return hit[0]

    def record(self, url: str) -> None:
        """Count one citation rendered as a link."""
        self.linked += 1
        self.ndlaw += url.startswith(_NDLAW)


# ---------------------------------------------------------------------------
# Status vocabularies
#
# Keyed on column header names.  The report's headings get rewritten from run
# to run; its column names are stable, and an unrecognized header simply
# renders as a plain cell.
# ---------------------------------------------------------------------------

_STATUS_HEADERS = {
    "result", "addressed", "quote check", "page check", "supports",
    "caption check", "fair characterization", "fairly characterized",
    "fair char.", "status", "verified", "page verified", "quote verified",
}
_FILE_HEADERS = {"matched file", "source file", "matched pdf"}

# Longest / most specific phrase first: "no quote" must beat bare "no", and
# "unverified" must beat "verified".
_STATUS_PHRASES: list[tuple[str, str]] = [
    ("does not support", "problem"),
    ("not addressed", "problem"),
    ("none found", "problem"),
    ("not found", "problem"),
    ("not verified", "problem"),
    ("discrepancy", "problem"),
    ("contradicted", "problem"),
    ("no quote", "caution"),
    ("unverified", "caution"),
    # A count proved by a sample, or a negative proved by a search, is
    # weaker than an enumeration: partial, even though it begins "Verified".
    ("sampled", "caution"),
    ("by absence", "caution"),
    ("partially", "caution"),
    ("partial", "caution"),
    ("unclear", "caution"),
    ("n/a", "neutral"),
    ("not applicable", "neutral"),
    ("verified", "ok"),
    ("supports", "ok"),
    ("confirmed", "ok"),
    ("yes", "ok"),
    ("no", "problem"),
]

_RANK = {"neutral": 0, "ok": 1, "caution": 2, "problem": 3}
_GLYPH = {"ok": "✓", "caution": "◐", "problem": "✗", "neutral": ""}


def _norm_header(cell: str) -> str:
    h = _plain(cell).lower().strip()
    h = h.rstrip("?").strip()
    return re.sub(r"\s+", " ", h)


def classify_status(cell: str) -> str:
    """Map a status cell to ok / caution / problem / neutral."""
    t = _plain(cell).lower().strip()
    t = t.replace("—", " ").replace("–", " ")
    t = re.sub(r"\s+", " ", t).strip(" .")
    if not t or t in {"-", "--", "—"}:
        return "neutral"
    for phrase, kind in _STATUS_PHRASES:
        if phrase in t:
            return kind
    return "neutral"


def classify_file_cell(cell: str) -> str:
    t = _plain(cell).lower().strip()
    if not t:
        return "neutral"
    if "none" in t or "not found" in t or "no copy" in t:
        return "problem"
    return "neutral"


# ---------------------------------------------------------------------------
# Block parsing
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^\s{0,3}(?:-{3,}|\*{3,}|_{3,})\s*$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
_BQ_RE = re.compile(r"^>\s?(.*)$")
_TABLE_DELIM_RE = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_PROV_RE = re.compile(r"^\*Report generated by .+\*$")
_CREDIT_RE = re.compile(r"^\*Claude skills crafted by .+\*$")
_SENTINEL_RE = re.compile(r"^[–—-]+\s*(Begin|End) Analysis\s*[–—-]+$",
                          re.IGNORECASE)


def _split_row(line: str) -> list[str]:
    """Split a markdown table row into cells, honoring escaped pipes."""
    s = line.strip()
    s = s.replace("\\|", "\x00")
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.replace("\x00", "|").strip() for c in s.split("|")]


def parse_blocks(lines: list[str]) -> list[dict]:
    """Parse markdown into a flat list of block dicts.

    Anything unrecognized falls through as a paragraph — the renderer never
    drops content, it only fails to enrich it.
    """
    blocks: list[dict] = []
    i = 0
    n = len(lines)
    para: list[str] = []

    def flush_para():
        nonlocal para
        if para:
            lines_ = [x.strip() for x in para if x.strip()]
            text = "\n".join(lines_)
            if text:
                if _PROV_RE.match(text):
                    blocks.append({"kind": "provenance", "text": text.strip("*")})
                elif _CREDIT_RE.match(text):
                    blocks.append({"kind": "credit", "text": text.strip("*")})
                else:
                    blocks.append({"kind": "para", "lines": lines_, "text": text})
            para = []

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            flush_para()
            i += 1
            continue

        if _SENTINEL_RE.match(stripped):
            flush_para()
            i += 1
            continue

        m = _HEADING_RE.match(stripped)
        if m:
            flush_para()
            blocks.append({"kind": "heading",
                           "level": min(len(m.group(1)), 6),
                           "text": m.group(2).strip()})
            i += 1
            continue

        if _HR_RE.match(line):
            flush_para()
            blocks.append({"kind": "hr"})
            i += 1
            continue

        # Table: a header row followed by a delimiter row.
        if "|" in stripped and i + 1 < n and _TABLE_DELIM_RE.match(lines[i + 1].strip()):
            flush_para()
            header = _split_row(lines[i])
            rows: list[list[str]] = []
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(_split_row(lines[i]))
                i += 1
            blocks.append({"kind": "table", "header": header, "rows": rows})
            continue

        if _BQ_RE.match(line):
            flush_para()
            inner: list[str] = []
            while i < n and _BQ_RE.match(lines[i]):
                inner.append(_BQ_RE.match(lines[i]).group(1))
                i += 1
            blocks.append({"kind": "quote", "blocks": parse_blocks(inner)})
            continue

        um, om = _UL_RE.match(line), _OL_RE.match(line)
        if um or om:
            flush_para()
            ordered = om is not None
            items: list[dict] = []
            while i < n:
                um2, om2 = _UL_RE.match(lines[i]), _OL_RE.match(lines[i])
                if not (um2 or om2):
                    # A wrapped continuation line belongs to the item above.
                    if (items and lines[i].strip()
                            and lines[i].startswith((" ", "\t"))):
                        items[-1]["text"] += " " + lines[i].strip()
                        i += 1
                        continue
                    break
                if (om2 is not None) != ordered and not items:
                    ordered = om2 is not None
                body = (om2.group(3) if om2 else um2.group(2)).strip()
                indent = len(om2.group(1) if om2 else um2.group(1))
                tm = _TASK_RE.match(body)
                if tm:
                    items.append({"text": tm.group(2).strip(),
                                  "task": True,
                                  "done": tm.group(1).lower() == "x",
                                  "indent": indent})
                else:
                    items.append({"text": body, "task": False, "indent": indent})
                i += 1
            blocks.append({"kind": "list", "ordered": ordered, "items": items})
            continue

        para.append(line)
        i += 1

    flush_para()
    return blocks


# ---------------------------------------------------------------------------
# Emission
# ---------------------------------------------------------------------------

def _slug(text: str, taken: set[str]) -> str:
    t = unicodedata.normalize("NFKD", _plain(text))
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^A-Za-z0-9]+", "-", t).strip("-").lower() or "section"
    base, k = t, 2
    while t in taken:
        t = f"{base}-{k}"
        k += 1
    taken.add(t)
    return t


class Renderer:
    def __init__(self, blocks: list[dict], linker: CiteLinker | None = None):
        self.blocks = blocks
        self.linker = linker
        self.sections: list[dict] = []
        self.taken: set[str] = set()
        self.title: str | None = None
        self.table_seq = 0
        self.checkbox_seq = 0
        self.footer: list[str] = []

    # -- section bookkeeping -------------------------------------------------

    def _section(self) -> dict:
        if not self.sections:
            self.sections.append({"id": _slug("report", self.taken),
                                  "title": "", "level": 2, "html": [],
                                  "problems": 0, "cautions": 0, "alert": False,
                                  "in_toc": False})
        return self.sections[-1]

    def _emit(self, html_str: str):
        self._section()["html"].append(html_str)

    def _inline(self, text: str, antecedent: str | None = None) -> str:
        """Inline markdown for the report's body, citations linked."""
        return render_inline(text, self.linker, antecedent)

    # -- blocks --------------------------------------------------------------

    def render(self) -> None:
        for b in self.blocks:
            self._block(b)

    def _block(self, b: dict, into: list[str] | None = None) -> None:
        kind = b["kind"]
        sink = self._emit if into is None else into.append

        if kind == "heading":
            self._heading(b, sink, standalone=into is None)
        elif kind == "para":
            body = "<br>".join(self._inline(x) for x in b.get("lines", [b["text"]]))
            sink(f"<p>{body}</p>")
        elif kind == "hr":
            sink("<hr>")
        elif kind == "list":
            sink(self._list(b))
        elif kind == "table":
            sink(self._table(b))
        elif kind == "quote":
            inner: list[str] = []
            alert = any(x["kind"] == "heading" and "⚠" in x["text"]
                        for x in b["blocks"])
            for sub in b["blocks"]:
                self._block(sub, into=inner)
            cls = "quote alert" if alert else "quote"
            if alert:
                self._section()["alert"] = True
            sink(f'<blockquote class="{cls}">' + "\n".join(inner) + "</blockquote>")
        elif kind == "provenance":
            self.footer.append(
                f'<p class="prov">{render_inline(b["text"])}</p>')
        elif kind == "credit":
            self.footer.append(
                f'<p class="credit">{render_inline(b["text"])}</p>')

    def _heading(self, b: dict, sink, standalone: bool) -> None:
        level, text = b["level"], b["text"]
        alert = "⚠" in text

        if level == 1 and self.title is None and standalone:
            self.title = _plain(text)
            return

        if not standalone:
            lv = min(max(level, 3), 6)
            cls = ' class="alert-h"' if alert else ""
            sink(f"<h{lv}{cls}>{self._inline(text)}</h{lv}>")
            return

        if level <= 2:
            sid = _slug(text, self.taken)
            self.sections.append({"id": sid, "title": _plain(text), "level": 2,
                                  "html": [], "problems": 0, "cautions": 0,
                                  "alert": alert, "in_toc": True})
            return

        sec = self._section()
        sid = _slug(text, self.taken)
        if alert:
            sec["alert"] = True
        cls = " alert-h" if alert else ""
        sec["html"].append(
            f'<h3 id="{sid}" class="sub{cls}">{self._inline(text)}</h3>')

    def _list(self, b: dict) -> str:
        tag = "ol" if b["ordered"] else "ul"
        out = [f'<{tag} class="md">']
        for item in b["items"]:
            if item["task"]:
                self.checkbox_seq += 1
                cid = f"cb{self.checkbox_seq}"
                checked = " checked" if item["done"] else ""
                out.append(
                    f'<li class="task"><label><input type="checkbox" '
                    f'data-cb="{cid}"{checked}> '
                    f'<span>{self._inline(item["text"])}</span></label></li>')
            else:
                out.append(f"<li>{self._inline(item['text'])}</li>")
        out.append(f"</{tag}>")
        return "\n".join(out)

    def _table(self, b: dict) -> str:
        header, rows = b["header"], b["rows"]
        ncols = len(header)
        norm = [_norm_header(h) for h in header]
        status_cols = {i for i, h in enumerate(norm) if h in _STATUS_HEADERS}
        file_cols = {i for i, h in enumerate(norm) if h in _FILE_HEADERS}
        # The Source Link label is the row's authority in normalized form: the
        # antecedent of an "Id." standing alone in the Citation column.
        cite_col = norm.index("citation") if "citation" in norm else None
        link_col = norm.index("source link") if "source link" in norm else None

        sec = self._section()
        self.table_seq += 1
        tid = f"t{self.table_seq}"

        body: list[str] = []
        n_problem = n_caution = 0
        for row in rows:
            cells = (row + [""] * ncols)[:ncols]
            worst = "neutral"
            tds: list[str] = []
            subject = None
            if cite_col is not None and link_col is not None:
                lm = _LINK_RE.search(cells[link_col])
                subject = _plain(lm.group(1)) if lm else None
            for idx, cell in enumerate(cells):
                kind = "neutral"
                if idx in status_cols:
                    kind = classify_status(cell)
                elif idx in file_cols:
                    kind = classify_file_cell(cell)
                if _RANK[kind] > _RANK[worst]:
                    worst = kind
                inner = self._inline(cell, subject if idx == cite_col else None)
                if kind in ("ok", "caution", "problem"):
                    gly = _GLYPH[kind]
                    inner = (f'<span class="badge b-{kind}">'
                             f'<span class="gly" aria-hidden="true">{gly}</span>'
                             f'{inner}</span>')
                first = ' class="c0"' if idx == 0 else ""
                tds.append(f"<td{first}>{inner}</td>")
            if worst == "problem":
                n_problem += 1
            elif worst == "caution":
                n_caution += 1
            body.append(f'<tr data-status="{worst}">' + "".join(tds) + "</tr>")

        sec["problems"] += n_problem
        sec["cautions"] += n_caution

        ths = "".join(f"<th>{render_inline(h)}</th>" for h in header)
        wide = " wide" if ncols >= 7 else ""
        table = (f'<div class="tbl-scroll"><table class="md{wide}" id="{tid}">'
                 f"<thead><tr>{ths}</tr></thead>"
                 f'<tbody>{"".join(body)}</tbody></table></div>')

        tools = ""
        if len(rows) >= 5 or n_problem or n_caution:
            only = ""
            if status_cols or file_cols:
                only = ('<label class="only"><input type="checkbox" '
                        'class="tbl-only"> Problems only</label>')
            tools = ('<div class="tbl-tools">'
                     '<input type="search" class="tbl-filter" '
                     'placeholder="Filter rows…" aria-label="Filter rows">'
                     f'{only}<span class="tbl-count"></span></div>')

        return f'<div class="tbl-wrap" data-for="{tid}">{tools}{table}</div>'


# ---------------------------------------------------------------------------
# Page assembly
# ---------------------------------------------------------------------------

_CSS = """\
:root{
  --bg:#ffffff; --surface:#f6f7f9; --surface-2:#eef1f5;
  --text:#1a1c20; --muted:#5a6069; --border:#d5dae1;
  --accent:#1f4e9c; --accent-soft:#e8eefb;
  --ok:#0b6b5e; --ok-bg:#e0f1ee;
  --caution:#8a5300; --caution-bg:#fbeed6;
  --problem:#8f1d4e; --problem-bg:#fae2ec;
  --serif:Charter,"Bitstream Charter","Iowan Old Style",Georgia,
    "Times New Roman",serif;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,
    sans-serif;
  --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
}
*{box-sizing:border-box;}
body{
  margin:0; background:var(--bg); color:var(--text);
  font-family:var(--serif); font-size:16px; line-height:1.55;
  -webkit-text-size-adjust:100%;
}
a{color:var(--accent);}
a:hover{text-decoration:none;}
a.cite{color:inherit; text-decoration-color:var(--accent);
  text-decoration-thickness:1px; text-underline-offset:2px;}
a.cite:hover{color:var(--accent); text-decoration:underline;
  text-decoration-thickness:2px;}
code{font-family:var(--mono); font-size:0.88em; background:var(--surface-2);
  padding:1px 4px; border-radius:3px;}

.page{display:grid; grid-template-columns:264px minmax(0,1fr); gap:32px;
  max-width:1400px; margin:0 auto; padding:0 28px 64px;}

/* ---- masthead ---- */
.masthead{grid-column:1/-1; border-bottom:2px solid var(--text);
  padding:26px 0 14px; margin-bottom:24px;}
.masthead .kicker{font-family:var(--sans); font-size:11px; font-weight:700;
  letter-spacing:.13em; text-transform:uppercase; color:var(--muted);}
.masthead h1{font-size:29px; line-height:1.2; margin:6px 0 0; font-weight:600;}

/* ---- table of contents ---- */
nav.toc{position:sticky; top:16px; align-self:start; max-height:calc(100vh - 32px);
  overflow:auto; font-family:var(--sans); font-size:13px; padding-bottom:24px;}
nav.toc .toc-h{font-size:11px; font-weight:700; letter-spacing:.1em;
  text-transform:uppercase; color:var(--muted); margin:0 0 10px;}
nav.toc ol{list-style:none; margin:0; padding:0;}
nav.toc li{margin:0 0 2px;}
nav.toc a{display:flex; gap:8px; align-items:baseline; text-decoration:none;
  color:var(--text); padding:4px 8px; border-radius:4px; border-left:2px solid transparent;}
nav.toc a:hover{background:var(--surface);}
nav.toc a.active{background:var(--accent-soft); border-left-color:var(--accent);
  font-weight:600;}
nav.toc .lbl{flex:1; min-width:0;}
nav.toc .n{font-variant-numeric:tabular-nums; font-size:11px; font-weight:700;
  padding:1px 6px; border-radius:9px;}
.n.problem{background:var(--problem-bg); color:var(--problem);}
.n.caution{background:var(--caution-bg); color:var(--caution);}

/* ---- triage banner ---- */
.banner{border:1px solid var(--border); border-left:4px solid var(--accent);
  background:var(--surface); border-radius:6px; padding:16px 18px;
  margin:0 0 28px; font-family:var(--sans); font-size:14px;}
.banner.clean{border-left-color:var(--ok);}
.banner h2{font-size:13px; letter-spacing:.09em; text-transform:uppercase;
  color:var(--muted); margin:0 0 10px; font-weight:700;}
.tallies{display:flex; flex-wrap:wrap; gap:10px; margin-bottom:10px;}
.tally{display:flex; align-items:baseline; gap:7px; padding:5px 11px;
  border-radius:16px; border:1px solid var(--border); background:var(--bg);}
.tally .v{font-size:17px; font-weight:700; font-variant-numeric:tabular-nums;}
.tally.problem{border-color:var(--problem); color:var(--problem);}
.tally.caution{border-color:var(--caution); color:var(--caution);}
.tally.ok{border-color:var(--ok); color:var(--ok);}
.jump{margin:0; padding:0; list-style:none; display:flex; flex-wrap:wrap; gap:6px;}
.jump li a{display:inline-block; padding:3px 9px; border-radius:12px;
  background:var(--bg); border:1px solid var(--border); font-size:12.5px;
  text-decoration:none;}

/* ---- sections ---- */
section{margin:0 0 34px; scroll-margin-top:16px;}
section > h2{font-family:var(--sans); font-size:18px; font-weight:700;
  margin:0 0 12px; padding-bottom:6px; border-bottom:1px solid var(--border);}
section.alert > h2{border-bottom-color:var(--problem); color:var(--problem);}
h3.sub{font-family:var(--sans); font-size:15px; font-weight:700;
  margin:20px 0 8px; scroll-margin-top:16px;}
h3.alert-h,h4.alert-h{color:var(--problem);}
p{margin:0 0 11px; max-width:74ch;}
ul.md,ol.md{margin:0 0 12px; padding-left:22px; max-width:74ch;}
ul.md li,ol.md li{margin:0 0 6px;}
li.task{list-style:none; margin-left:-20px;}
li.task label{display:flex; gap:8px; align-items:baseline; cursor:pointer;}
blockquote.quote{margin:0 0 14px; padding:12px 16px; border-left:3px solid var(--border);
  background:var(--surface);}
blockquote.quote p{margin-bottom:8px;}
blockquote.quote p:last-child{margin-bottom:0;}
blockquote.alert{border-left-color:var(--problem); background:var(--problem-bg);}
blockquote.alert h3,blockquote.alert h4{margin-top:0; color:var(--problem);}
hr{border:0; border-top:1px solid var(--border); margin:26px 0;}

/* ---- tables ---- */
.tbl-wrap{margin:0 0 18px;}
.tbl-tools{display:flex; align-items:center; gap:12px; margin-bottom:6px;
  font-family:var(--sans); font-size:12.5px; color:var(--muted);}
.tbl-filter{font:inherit; padding:4px 9px; border:1px solid var(--border);
  border-radius:4px; min-width:190px; background:var(--bg); color:var(--text);}
.tbl-tools .only{display:flex; align-items:center; gap:5px; cursor:pointer;
  user-select:none;}
.tbl-count{margin-left:auto; font-variant-numeric:tabular-nums;}
.tbl-scroll{overflow-x:auto; border:1px solid var(--border); border-radius:6px;}
table.md{border-collapse:collapse; width:100%; font-family:var(--sans);
  font-size:13.5px; line-height:1.45;}
table.md.wide{font-size:12.5px;}
table.md th{position:sticky; top:0; background:var(--surface-2); text-align:left;
  font-weight:700; padding:8px 10px; border-bottom:1px solid var(--border);
  white-space:nowrap; z-index:1;}
table.md td{padding:8px 10px; border-bottom:1px solid var(--border);
  vertical-align:top;}
table.md tbody tr:nth-child(even){background:var(--surface);}
table.md tbody tr:last-child td{border-bottom:0;}
table.md td.c0{font-variant-numeric:tabular-nums; white-space:nowrap;
  color:var(--muted);}
table.md tr[data-status="problem"] td.c0{color:var(--problem); font-weight:700;}
tr.hide{display:none;}

/* Badges carry a glyph and their text label; color is never load-bearing. */
.badge{display:inline-flex; gap:5px; align-items:baseline; padding:1px 7px 2px;
  border-radius:10px; font-weight:600; white-space:normal;}
.badge .gly{font-weight:700;}
.b-ok{background:var(--ok-bg); color:var(--ok);}
.b-caution{background:var(--caution-bg); color:var(--caution);}
.b-problem{background:var(--problem-bg); color:var(--problem);}

/* ---- footer ---- */
footer.report{grid-column:1/-1; margin-top:12px; padding-top:14px;
  border-top:1px solid var(--border); font-family:var(--sans); font-size:12px;
  color:var(--muted);}
footer.report p{margin:0 0 4px; max-width:none;}
.prov{font-style:italic;}

@media (max-width:900px){
  .page{grid-template-columns:minmax(0,1fr); gap:0;}
  nav.toc{position:static; max-height:none; margin-bottom:24px;
    border-bottom:1px solid var(--border); padding-bottom:12px;}
}

/* ---- print: this is the chambers deliverable ---- */
@media print{
  @page{margin:0.7in;}
  html,body{background:#fff; color:#000; font-size:10.5pt;}
  .page{display:block; max-width:none; padding:0;}
  nav.toc,.tbl-tools,.jump{display:none !important;}
  .masthead{border-bottom:1.5pt solid #000; padding-top:0;}
  .masthead h1{font-size:19pt;}
  .banner{border:0.5pt solid #000; border-left:2pt solid #000;
    background:transparent; break-inside:avoid;}
  section{break-inside:auto;}
  section > h2{break-after:avoid;}
  h3.sub{break-after:avoid;}
  .tbl-scroll{overflow:visible; border:0.5pt solid #000;}
  table.md{font-size:8.5pt;}
  table.md.wide{font-size:7.6pt;}
  table.md th{position:static; background:#e8e8e8; -webkit-print-color-adjust:exact;
    print-color-adjust:exact;}
  thead{display:table-header-group;}
  tr{break-inside:avoid;}
  tr.hide{display:table-row;}
  .badge{border:0.5pt solid #000; background:transparent !important;
    color:#000 !important; padding:0 3px;}
  blockquote.alert{background:transparent; border-left:2pt solid #000;}
  a{color:#000; text-decoration:none;}
  a[href^="http"]:not(.cite)::after{content:" \\003c" attr(href) "\\003e";
    font-size:7.5pt; color:#333; word-break:break-all;}
}
"""

_JS = """\
(function () {
  'use strict';

  // --- per-table filter + problems-only toggle ---
  document.querySelectorAll('.tbl-wrap').forEach(function (wrap) {
    var table = wrap.querySelector('table');
    if (!table) { return; }
    var rows = Array.prototype.slice.call(table.tBodies[0].rows);
    var filter = wrap.querySelector('.tbl-filter');
    var only = wrap.querySelector('.tbl-only');
    var count = wrap.querySelector('.tbl-count');
    var total = rows.length;

    function apply() {
      var q = filter && filter.value ? filter.value.toLowerCase().trim() : '';
      var problemsOnly = !!(only && only.checked);
      var shown = 0;
      rows.forEach(function (tr) {
        var st = tr.getAttribute('data-status');
        var hit = !q || tr.textContent.toLowerCase().indexOf(q) !== -1;
        var keep = hit && (!problemsOnly || st === 'problem' || st === 'caution');
        tr.classList.toggle('hide', !keep);
        if (keep) { shown += 1; }
      });
      if (count) {
        count.textContent = shown === total
          ? total + ' rows'
          : shown + ' of ' + total + ' rows';
      }
    }

    if (filter) { filter.addEventListener('input', apply); }
    if (only) { only.addEventListener('change', apply); }
    apply();
  });

  // --- checkbox worklist, persisted per report ---
  var KEY = 'jetredline-analysis:' + (document.body.dataset.reportKey || 'default');
  var saved = {};
  try { saved = JSON.parse(localStorage.getItem(KEY) || '{}') || {}; } catch (e) { saved = {}; }
  var boxes = document.querySelectorAll('input[data-cb]');
  boxes.forEach(function (box) {
    var id = box.getAttribute('data-cb');
    if (Object.prototype.hasOwnProperty.call(saved, id)) { box.checked = !!saved[id]; }
    box.addEventListener('change', function () {
      saved[id] = box.checked;
      try { localStorage.setItem(KEY, JSON.stringify(saved)); } catch (e) { /* private mode */ }
    });
  });

  // --- table-of-contents scrollspy ---
  var links = {};
  document.querySelectorAll('nav.toc a[href^="#"]').forEach(function (a) {
    links[a.getAttribute('href').slice(1)] = a;
  });
  var sections = document.querySelectorAll('section[id]');
  if (sections.length && 'IntersectionObserver' in window) {
    var visible = {};
    var obs = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) { visible[en.target.id] = en.isIntersecting; });
      var current = null;
      sections.forEach(function (s) { if (!current && visible[s.id]) { current = s.id; } });
      Object.keys(links).forEach(function (id) {
        links[id].classList.toggle('active', id === current);
      });
    }, { rootMargin: '-8% 0px -75% 0px' });
    sections.forEach(function (s) { obs.observe(s); });
  }
}());
"""


def _banner(sections: list[dict], n_tables: int) -> str:
    problems = sum(s["problems"] for s in sections)
    cautions = sum(s["cautions"] for s in sections)
    alerts = [s for s in sections if s["alert"]]
    flagged = [s for s in sections if s["problems"] or s["cautions"]]

    tallies = []
    if problems:
        tallies.append('<span class="tally problem"><span class="v">'
                       f'{problems}</span> flagged rows</span>')
    if cautions:
        tallies.append('<span class="tally caution"><span class="v">'
                       f'{cautions}</span> partial / unverified</span>')
    if not problems and not cautions:
        tallies.append('<span class="tally ok"><span class="v">0</span>'
                       ' flagged rows</span>')
    tallies.append(f'<span class="tally"><span class="v">{n_tables}</span>'
                   " tables</span>")

    jumps = []
    for s in alerts:
        if s["title"]:
            jumps.append(f'<li><a href="#{s["id"]}">⚠ {html.escape(s["title"])}</a></li>')
    for s in flagged:
        if s["alert"] or not s["title"]:
            continue
        bits = []
        if s["problems"]:
            bits.append(f'{s["problems"]} flagged')
        if s["cautions"]:
            bits.append(f'{s["cautions"]} partial')
        jumps.append(f'<li><a href="#{s["id"]}">{html.escape(s["title"])}'
                     f' · {" / ".join(bits)}</a></li>')

    cls = "banner" if (problems or cautions or alerts) else "banner clean"
    head = "Where to look first" if jumps else "Summary"
    body = [f'<div class="{cls}">', f"<h2>{head}</h2>",
            '<div class="tallies">' + "".join(tallies) + "</div>"]
    if jumps:
        body.append('<ul class="jump">' + "".join(jumps) + "</ul>")
    else:
        # Never let "0 flagged" read as a clean bill of health: only columns
        # with a recognized status vocabulary are counted, and a report's
        # findings often live in tables that have none.
        body.append("<p>No table row carries a flagged status. Findings can "
                    "still sit in tables without a status column and in the "
                    "narrative sections below — read on.</p>")
    body.append("</div>")
    return "\n".join(body)


def _toc(sections: list[dict]) -> str:
    items = []
    for s in sections:
        if not s["in_toc"] or not s["title"]:
            continue
        badge = ""
        if s["problems"]:
            badge = f'<span class="n problem">{s["problems"]}</span>'
        elif s["cautions"]:
            badge = f'<span class="n caution">{s["cautions"]}</span>'
        label = ("⚠ " if s["alert"] else "") + html.escape(s["title"])
        items.append(f'<li><a href="#{s["id"]}">'
                     f'<span class="lbl">{label}</span>{badge}</a></li>')
    if not items:
        return ""
    return ('<nav class="toc" aria-label="Contents"><p class="toc-h">Contents</p>'
            "<ol>" + "".join(items) + "</ol></nav>")


def title_from_stem(stem: str) -> str:
    """Turn ``20990001_Example-County-v-Doe-Construction_Opinion-ANALYSIS`` into a
    human title.  The tab and the masthead have to name the case."""
    t = re.sub(r"[-_]ANALYSIS$", "", stem, flags=re.IGNORECASE)
    t = t.replace("_", " · ").replace("-", " ")
    return re.sub(r"\s+", " ", t).strip()


def build_page(md_text: str, title: str | None = None,
               cite_review: str | None = None,
               fallback_title: str | None = None,
               linker: CiteLinker | None = None) -> str:
    """Render an analysis markdown report to a self-contained HTML page.

    ``linker`` (a ``CiteLinker`` built from the same ``md_text``) turns the
    report's citations into links; without one they stay text.
    """
    blocks = parse_blocks(md_text.split("\n"))
    r = Renderer(blocks, linker)
    r.render()

    doc_title = (title or r.title or fallback_title or "JetRedline Analysis")

    body: list[str] = []
    for s in r.sections:
        if not s["html"]:
            continue
        cls = ' class="alert"' if s["alert"] else ""
        head = (f'<h2>{html.escape(s["title"])}</h2>' if s["title"] else "")
        body.append(f'<section id="{s["id"]}"{cls}>{head}'
                    + "\n".join(s["html"]) + "</section>")

    links = ""
    if cite_review:
        links = ('<p class="jump-cite"><a href="'
                 + html.escape(cite_review, quote=True)
                 + '">Open the citation review page →</a></p>')

    footer = ("<footer class=\"report\">" + "\n".join(r.footer) + "</footer>"
              if r.footer else "")

    key = _slug(doc_title, set())
    esc_title = html.escape(doc_title)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{esc_title}</title>
<style>
{_CSS}</style>
</head>
<body data-report-key="{html.escape(key, quote=True)}">
<div class="page">
  <header class="masthead">
    <div class="kicker">JetRedline Analysis</div>
    <h1>{esc_title}</h1>
  </header>
{_toc(r.sections)}
  <main>
{_banner(r.sections, r.table_seq)}
{links}
{chr(10).join(body)}
  </main>
{footer}
</div>
<script>
{_JS}</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Coverage check
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")


def _norm_probe(s: str) -> str:
    """Normalize for the coverage comparison.

    Whitespace, emphasis markers, and backticks are syntax on the markdown
    side and absent (or re-wrapped) on the HTML side; comparing without them
    is what keeps the check honest about real content loss instead of
    reporting phantom misses.
    """
    return re.sub(r"[\s*`]+", "", s)


def coverage_misses(md_text: str, page: str) -> list[tuple[int, str]]:
    """Return (line_number, probe) for source lines whose text is missing.

    The renderer's one hard invariant is that it never silently drops
    content.  For each non-blank source line we take its longest run of
    ordinary characters and confirm it survived into the page text.
    """
    # Compare whitespace-free: stripping tags splices words together
    # ("<em>Martinez</em>," -> "Martinez,") and paragraphs are re-wrapped,
    # so any space-sensitive comparison reports phantom losses.
    text = _norm_probe(html.unescape(_TAG_RE.sub("", page)))
    misses: list[tuple[int, str]] = []
    for lineno, raw in enumerate(md_text.split("\n"), 1):
        line = raw.strip()
        if not line or _SENTINEL_RE.match(line):
            continue
        # Drop list markers before probing: an <ol> renders "1." as chrome,
        # not as text, so a probe carrying the marker never matches.
        stripped = _plain(line).lstrip("#>| ").strip()
        stripped = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", stripped)
        stripped = re.sub(r"^\[[ xX]\]\s+", "", stripped).strip()
        if _TABLE_DELIM_RE.match(line) or _HR_RE.match(line):
            continue
        runs = [x for x in re.split(r"[|`*_\[\]()<>]+", stripped) if len(x.strip()) >= 14]
        if not runs:
            continue
        probe = max(runs, key=len).strip()
        if _norm_probe(probe) not in text:
            misses.append((lineno, re.sub(r"\s+", " ", probe)[:70]))
    return misses


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Render a JetRedline -ANALYSIS.md report as HTML")
    ap.add_argument("input", help="path to the -ANALYSIS.md report")
    ap.add_argument("-o", "--output", help="output .html path "
                    "(default: input with .html suffix)")
    ap.add_argument("--title", help="page title (default: first H1, else filename)")
    ap.add_argument("--cite-review", help="path to the -CITE-REVIEW.html page "
                    "to link from the report")
    ap.add_argument("--check", action="store_true",
                    help="verify every source line survived into the page")
    args = ap.parse_args()

    src = Path(args.input)
    if not src.is_file():
        print(f"error: no such file: {src}", file=sys.stderr)
        return 1

    md_text = src.read_text(encoding="utf-8")
    try:
        linker = CiteLinker(md_text)
    except ImportError as e:
        linker = None
        print("analysis_to_html: WARNING: citations are NOT linked: jetcite "
              f"could not be imported ({type(e).__name__}: {e}). Run this "
              "script with the skill's venv python.", file=sys.stderr)
    page = build_page(md_text, title=args.title or None,
                      cite_review=args.cite_review,
                      fallback_title=title_from_stem(src.stem),
                      linker=linker)

    out = Path(args.output) if args.output else src.with_suffix(".html")
    out.write_text(page, encoding="utf-8")

    blocks = parse_blocks(md_text.split("\n"))
    r = Renderer(blocks)
    r.render()
    problems = sum(s["problems"] for s in r.sections)
    cautions = sum(s["cautions"] for s in r.sections)
    sections = sum(1 for s in r.sections if s["in_toc"] and s["title"])

    print(f"analysis_to_html: wrote {out} "
          f"({sections} sections, {r.table_seq} tables, "
          f"{problems} flagged rows, {cautions} partial/unverified)")
    if linker is not None:
        line = (f"analysis_to_html: {linker.linked} citations linked "
                f"({linker.ndlaw} to ndlaw.org, "
                f"{linker.linked - linker.ndlaw} to official sources)")
        if linker.unlinked:
            line += (f"; {linker.unlinked} left as text (a short form with "
                     "no full citation beside it, or no known source)")
        print(line)
        if linker.errors:
            print(f"analysis_to_html: WARNING: the citation scanner failed on "
                  f"{linker.errors} passage(s); their citations are not "
                  "linked.", file=sys.stderr)

    if args.check:
        misses = coverage_misses(md_text, page)
        if misses:
            print(f"analysis_to_html: {len(misses)} source line(s) missing "
                  f"from the page:", file=sys.stderr)
            for lineno, probe in misses[:20]:
                print(f"  line {lineno}: {probe}", file=sys.stderr)
            return 3
        print("analysis_to_html: coverage check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
