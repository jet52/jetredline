#!/usr/bin/env python3
"""Extract plain-text/markdown from a .docx draft for JetRedline.

Deterministic .docx -> markdown conversion so the draft's text never has to
be transcribed through model context.  Operates on the ZIP archive directly
(zipfile + defusedxml), like apply_edits.py — no unpack/pack pipeline, no
dependency on the docx plugin.

Behavior:
    - Paragraphs are emitted in document order, separated by blank lines
      (table-cell paragraphs included; text boxes are skipped).
    - Tracked changes resolve to the "as accepted" view: inserted text
      (w:ins) is included, deleted text (w:delText) is excluded.
    - Footnotes become markdown references: [^3] in the body, with
      "[^3]: text" definitions appended after a --- separator.
    - Literal paragraph markers ("[¶ 12]", "¶12") pass through untouched.
      When the draft instead uses Word automatic numbering, the visible
      marker is reconstructed from numbering.xml (lvlText + counters) and
      prefixed to each numbered paragraph, so downstream tools
      (cite_check.py / cite_review.py) see the same ¶ numbers Word shows.
      Numbering attached through paragraph styles (e.g. the ND chambers
      template's MainBody style, "[¶%1]") is resolved down the basedOn
      chain; numId=0 (how BlockQuote/continuation styles disable
      numbering) suppresses the marker.
    - Field instruction text (w:instrText), comment/text-box content, and
      mc:Fallback duplicates are excluded.
    - Structure that lives only in Word formatting is marked in markdown, so
      downstream tools read it instead of guessing from text shape:
        * Heading-styled paragraphs (a "heading N" style anywhere in the
          basedOn chain) become "# I", "## A", "### 1" by heading level.
        * Block-quote paragraphs get a "> " prefix on every line.  A
          paragraph is a block quote when its style chain is quote-named
          (BlockQuote, Quote, Block Text), or when it has an effective left
          indent of at least 430 twips and is not hanging, numbered,
          centered, in a table, or a heading.  jetcite's Id. resolution
          skips citations on "> " lines: a case cited inside a quotation is
          the quoted author's, not the writer's.
      The markers are extraction artifacts, not draft text: an edit's
      search string must never include them (apply_edits.py strips a
      leading marker if one is copied).
    - Concealed text is left out: runs formatted as hidden, coloured to
      match their background, or set at 2pt or smaller (hidden_docx.py), and
      runs of four or more invisible Unicode characters. The extraction is
      the draft a reader of the printed page sees; what was left out is
      counted in the stderr summary and reported by hidden_scan.py, never
      shown here.

Usage:
    python extract_text.py --input draft.docx [--output draft.md]

Without --output, markdown goes to stdout.  A one-line summary always goes
to stderr, including whether the input already carries tracked changes.

Exit codes:
    0 — success
    2 — argument/setup error (missing file, not a .docx, no document.xml)
"""

import argparse
import re
import sys
import zipfile
from pathlib import Path

import defusedxml.minidom

try:  # concealed-text detection; extraction still works without it
    import hidden_docx
    import hidden_text
except ImportError:  # pragma: no cover - a partial install
    hidden_docx = None
    hidden_text = None

# Subtrees whose text must not leak into the extraction (by localName).
_SKIP_SUBTREES = {
    "pPr",          # paragraph properties (numbering lvlText lives elsewhere)
    "rPr",          # run properties
    "txbxContent",  # text boxes (classic VML and DrawingML both wrap in this)
    "Fallback",     # mc:Fallback — duplicate of mc:Choice content
    "instrText",    # field codes (e.g. " HYPERLINK ... ")
    "delInstrText",
    "delText",      # tracked deletions — extraction is the "as accepted" view
}

_LITERAL_PARA_MARKER_RE = re.compile(r"^\[?¶\s*\d+")


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------

def _local_name(node) -> str:
    return node.localName or ""


def _strip_invisible_runs(text: str, counter: list | None = None) -> str:
    """Remove runs of four or more invisible characters (a tag-block or
    variation-selector payload). Shorter runs stay: a stray zero-width space
    is noise, and removing it would make an edit's search text miss."""
    if hidden_text is None or not text:
        return text
    out: list[str] = []
    run: list[str] = []

    def flush():
        if len(run) >= hidden_docx.MIN_INVISIBLE_RUN:
            if counter is not None:
                counter.append(len(run))
        else:
            out.extend(run)
        run.clear()

    for ch in text:
        if hidden_text._is_invisible_char(ch):
            run.append(ch)
        else:
            flush()
            out.append(ch)
    flush()
    return "".join(out)


def _para_text(para_elem, footnote_refs: list, concealed=None,
               counter: list | None = None) -> str:
    """Concatenate the visible text of one w:p, in document order.

    Appends any footnote-reference ids encountered to ``footnote_refs`` and
    emits a markdown [^id] marker in their place. Runs in ``concealed`` (see
    hidden_docx.concealed_run_nodes) are left out, their lengths appended to
    ``counter``.
    """
    parts: list[str] = []

    def walk(node):
        for child in node.childNodes:
            if child.nodeType != child.ELEMENT_NODE:
                continue
            name = _local_name(child)
            if name in _SKIP_SUBTREES:
                continue
            if name == "r" and concealed and child in concealed:
                if counter is not None:
                    counter.append(len(hidden_docx._run_text(child)))
                continue
            if name == "p" and child is not para_elem:
                # Nested paragraph (shouldn't survive _SKIP_SUBTREES, but
                # never merge another paragraph's text into this one).
                continue
            if name == "t":
                parts.append("".join(
                    t.data for t in child.childNodes
                    if t.nodeType in (t.TEXT_NODE, t.CDATA_SECTION_NODE)))
            elif name == "tab":
                parts.append("\t")
            elif name in ("br", "cr"):
                parts.append("\n")
            elif name == "noBreakHyphen":
                parts.append("-")
            elif name == "footnoteReference":
                ref_id = child.getAttribute("w:id")
                if ref_id:
                    footnote_refs.append(ref_id)
                    parts.append(f"[^{ref_id}]")
            else:
                walk(child)

    walk(para_elem)
    return _strip_invisible_runs("".join(parts), counter)


def _body_paragraphs(dom) -> list:
    """All w:p elements in document order, excluding text-box content."""
    paras = []
    for p in dom.getElementsByTagName("w:p"):
        node = p.parentNode
        skip = False
        while node is not None and node.nodeType == node.ELEMENT_NODE:
            if _local_name(node) in ("txbxContent", "Fallback"):
                skip = True
                break
            node = node.parentNode
        if not skip:
            paras.append(p)
    return paras


# ---------------------------------------------------------------------------
# Automatic-numbering reconstruction (numbering.xml)
# ---------------------------------------------------------------------------

def _int_to_roman(n: int) -> str:
    vals = ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"),
            (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"),
            (5, "v"), (4, "iv"), (1, "i"))
    out = []
    for v, s in vals:
        while n >= v:
            out.append(s)
            n -= v
    return "".join(out)


def _int_to_letter(n: int) -> str:
    # 1 -> a, 26 -> z, 27 -> aa (Word wraps this way)
    out = []
    n -= 1
    while True:
        out.append(chr(ord("a") + n % 26))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(out))


def _format_counter(value: int, num_fmt: str) -> str | None:
    if num_fmt == "decimal":
        return str(value)
    if num_fmt == "lowerLetter":
        return _int_to_letter(value)
    if num_fmt == "upperLetter":
        return _int_to_letter(value).upper()
    if num_fmt == "lowerRoman":
        return _int_to_roman(value)
    if num_fmt == "upperRoman":
        return _int_to_roman(value).upper()
    if num_fmt == "none":
        return ""
    return None  # bullet / unsupported format — no marker


def _first_val(elem, tag: str) -> str | None:
    nodes = elem.getElementsByTagName(tag)
    return nodes[0].getAttribute("w:val") if nodes else None


class _Numbering:
    """Minimal resolver for Word list numbering.

    Handles the shapes that occur in opinion/memo drafts: per-level numFmt,
    start, lvlText (with %k placeholders), and w:num startOverride.  Counters
    nest: incrementing a level resets deeper levels of the same numId.
    """

    def __init__(self, xml_bytes: bytes | None):
        # abstractNumId -> {ilvl -> {"fmt", "start", "text"}}
        self._abstract: dict[str, dict[int, dict]] = {}
        # numId -> (abstractNumId, {ilvl -> start_override})
        self._nums: dict[str, tuple[str, dict[int, int]]] = {}
        # (numId, ilvl) -> current counter value
        self._counters: dict[tuple[str, int], int] = {}
        if xml_bytes:
            self._parse(xml_bytes)

    def _parse(self, xml_bytes: bytes) -> None:
        dom = defusedxml.minidom.parseString(xml_bytes)
        for an in dom.getElementsByTagName("w:abstractNum"):
            an_id = an.getAttribute("w:abstractNumId")
            levels = {}
            for lvl in an.getElementsByTagName("w:lvl"):
                ilvl = int(lvl.getAttribute("w:ilvl") or 0)
                start = _first_val(lvl, "w:start")
                levels[ilvl] = {
                    "fmt": _first_val(lvl, "w:numFmt") or "decimal",
                    "start": int(start) if start else 1,
                    "text": _first_val(lvl, "w:lvlText") or "%1.",
                }
            self._abstract[an_id] = levels
        for num in dom.getElementsByTagName("w:num"):
            num_id = num.getAttribute("w:numId")
            abstract_id = _first_val(num, "w:abstractNumId")
            overrides = {}
            for ov in num.getElementsByTagName("w:lvlOverride"):
                ilvl = int(ov.getAttribute("w:ilvl") or 0)
                so = _first_val(ov, "w:startOverride")
                if so:
                    overrides[ilvl] = int(so)
            if abstract_id is not None:
                self._nums[num_id] = (abstract_id, overrides)

    def _level(self, num_id: str, ilvl: int) -> dict | None:
        entry = self._nums.get(num_id)
        if not entry:
            return None
        return self._abstract.get(entry[0], {}).get(ilvl)

    def _start(self, num_id: str, ilvl: int) -> int:
        entry = self._nums.get(num_id)
        if entry and ilvl in entry[1]:
            return entry[1][ilvl]
        level = self._level(num_id, ilvl)
        return level["start"] if level else 1

    def marker(self, num_id: str, ilvl: int) -> str | None:
        """Advance the counter for (num_id, ilvl) and render the marker."""
        level = self._level(num_id, ilvl)
        if level is None:
            return None
        key = (num_id, ilvl)
        if key in self._counters:
            self._counters[key] += 1
        else:
            self._counters[key] = self._start(num_id, ilvl)
        # Incrementing a level restarts deeper levels of the same list.
        for other_id, other_lvl in list(self._counters):
            if other_id == num_id and other_lvl > ilvl:
                del self._counters[(other_id, other_lvl)]

        def sub(m):
            k = int(m.group(1))
            value = self._counters.get((num_id, k - 1))
            if value is None:
                value = self._start(num_id, k - 1)
            lvl_k = self._level(num_id, k - 1) or {"fmt": "decimal"}
            rendered = _format_counter(value, lvl_k["fmt"])
            return rendered if rendered is not None else ""

        if _format_counter(1, level["fmt"]) is None:
            return None  # bullet or unsupported — omit marker
        return re.sub(r"%(\d)", sub, level["text"])


def _child(elem, tag: str):
    """First direct child element named ``tag``, or None.

    Direct children only: a w:pPr can carry a w:pPrChange holding the
    paragraph's *previous* properties, which a subtree search would find.
    """
    for c in elem.childNodes:
        if c.nodeType == c.ELEMENT_NODE and c.nodeName == tag:
            return c
    return None


def _twips(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ind_attrs(ppr) -> dict[str, int]:
    """The w:ind attributes a pPr sets itself: left / hanging / firstLine."""
    out: dict[str, int] = {}
    ind = _child(ppr, "w:ind") if ppr is not None else None
    if ind is None:
        return out
    for key, attrs in (("left", ("w:left", "w:start")),
                       ("hanging", ("w:hanging",)),
                       ("firstLine", ("w:firstLine",))):
        for attr in attrs:
            v = _twips(ind.getAttribute(attr)) if ind.hasAttribute(attr) else None
            if v is not None:
                out[key] = v
                break
    return out


def _jc(ppr) -> str | None:
    jc = _child(ppr, "w:jc") if ppr is not None else None
    return (jc.getAttribute("w:val") or None) if jc is not None else None


def _parse_styles(xml_bytes: bytes | None) -> dict[str, dict]:
    """Map styleId -> properties of each paragraph style.

    numId/ilvl are the style's own w:numPr contributions (either may be
    None — Word merges them down the basedOn chain, e.g. Heading2 supplies
    only ilvl and inherits numId from Heading1).  name, ind and jc are the
    style's display name and its own indent / alignment settings, also
    merged down the chain by the callers.  The document's default paragraph
    style (what a paragraph with no w:pStyle uses) is stored under the key
    ``None``.
    """
    styles: dict[str, dict] = {}
    if not xml_bytes:
        return styles
    dom = defusedxml.minidom.parseString(xml_bytes)
    for style in dom.getElementsByTagName("w:style"):
        if style.getAttribute("w:type") != "paragraph":
            continue
        style_id = style.getAttribute("w:styleId")
        ppr = _child(style, "w:pPr")
        entry = {"basedOn": _first_val(style, "w:basedOn"),
                 "numId": None, "ilvl": None,
                 "name": _first_val(style, "w:name") or "",
                 "ind": _ind_attrs(ppr), "jc": _jc(ppr)}
        if style.getAttribute("w:default") in ("1", "true", "on"):
            styles[None] = entry
        for numpr in style.getElementsByTagName("w:numPr"):
            entry["numId"] = _first_val(numpr, "w:numId")
            ilvl = _first_val(numpr, "w:ilvl")
            entry["ilvl"] = int(ilvl) if ilvl is not None else None
            break
        styles[style_id] = entry
    return styles


def _para_num_pr(para_elem, styles: dict[str, dict]) -> tuple[str, int] | None:
    """Resolve the paragraph's effective (numId, ilvl), or None.

    Word semantics: direct w:numPr on the paragraph overrides the paragraph
    style; missing pieces (numId or ilvl) fall through to the pStyle's
    basedOn chain.  numId="0" turns numbering off (how templates make
    block-quote/continuation styles unnumbered).
    """
    num_id = None
    ilvl = None
    style_id = None
    for ppr in para_elem.getElementsByTagName("w:pPr"):
        if ppr.parentNode is not para_elem:
            continue
        style_id = _first_val(ppr, "w:pStyle")
        for numpr in ppr.getElementsByTagName("w:numPr"):
            num_id = _first_val(numpr, "w:numId")
            lvl = _first_val(numpr, "w:ilvl")
            ilvl = int(lvl) if lvl is not None else None
            break
        break
    seen = set()
    while style_id and style_id in styles and style_id not in seen:
        seen.add(style_id)
        entry = styles[style_id]
        if num_id is None and entry["numId"] is not None:
            num_id = entry["numId"]
        if ilvl is None and entry["ilvl"] is not None:
            ilvl = entry["ilvl"]
        style_id = entry["basedOn"]
    if not num_id or num_id == "0":
        return None
    return num_id, ilvl if ilvl is not None else 0


# ---------------------------------------------------------------------------
# Headings and block quotes (structure carried only by Word formatting)
# ---------------------------------------------------------------------------

# Left indent, in twips, from which a paragraph reads as set off from the
# body (0.3 inch).  The same threshold cite_review.py uses for display.
_QUOTE_INDENT_TWIPS = 430

_HEADING_NAME_RE = re.compile(r"heading\s*([1-9])$", re.IGNORECASE)


def _style_chain(style_id, styles: dict) -> list[tuple[object, dict]]:
    """(styleId, entry) for a style and its basedOn ancestors, nearest first.

    A paragraph with no pStyle (``style_id`` None) uses the default style.
    """
    chain = []
    seen = set()
    while style_id in styles and style_id not in seen:
        seen.add(style_id)
        chain.append((style_id, styles[style_id]))
        style_id = styles[style_id]["basedOn"]
        if style_id is None:
            break
    return chain


def _in_table(para_elem) -> bool:
    node = para_elem.parentNode
    while node is not None and node.nodeType == node.ELEMENT_NODE:
        if _local_name(node) == "tbl":
            return True
        node = node.parentNode
    return False


def _para_structure(para_elem, styles: dict[str, dict]) -> tuple[str | None, int]:
    """Classify a paragraph from its formatting.

    Returns ("heading", level), ("quote", 0) for a quote-named style,
    ("indent", 0) for a paragraph that is only *indented* like a block quote
    (the caller decides whether indentation means quoting in this document),
    or (None, 0).

    Headings go by style name, never by w:outlineLvl: the ND chambers
    template gives its body style (MainBody) outline level 3 and its byline
    level 0, so outline level does not mean "heading" there.
    """
    ppr = _child(para_elem, "w:pPr")
    pstyle = _child(ppr, "w:pStyle") if ppr is not None else None
    style_id = pstyle.getAttribute("w:val") if pstyle is not None else None
    chain = _style_chain(style_id, styles)

    for sid, entry in chain:
        for label in (entry["name"], sid or ""):
            m = _HEADING_NAME_RE.match(label.strip())
            if m:
                return "heading", int(m.group(1))

    for sid, entry in chain:
        for label in (entry["name"], sid or ""):
            squeezed = re.sub(r"[\s_-]+", "", label).lower()
            if "quote" in squeezed or "blocktext" in squeezed:
                return "quote", 0

    # Effective indent and alignment: the paragraph's own settings, then the
    # style chain, attribute by attribute.
    ind = dict(_ind_attrs(ppr))
    jc = _jc(ppr)
    if "firstLine" in ind:
        ind.setdefault("hanging", 0)  # a direct first-line indent replaces it
    for _sid, entry in chain:
        for key, value in entry["ind"].items():
            if key == "hanging" and "firstLine" in ind:
                continue
            ind.setdefault(key, value)
        if jc is None:
            jc = entry["jc"]
    if (ind.get("left", 0) >= _QUOTE_INDENT_TWIPS
            and ind.get("hanging", 0) <= 0
            and jc not in ("center", "right", "end")
            and _para_num_pr(para_elem, styles) is None
            and not _in_table(para_elem)):
        return "indent", 0
    return None, 0


def _mark_heading(text: str, level: int) -> str:
    return "#" * min(level, 6) + " " + " ".join(text.split())


def _mark_quote(text: str) -> str:
    return "\n".join(("> " + line.strip()).rstrip()
                     for line in text.strip().split("\n"))


# ---------------------------------------------------------------------------
# Footnotes
# ---------------------------------------------------------------------------

def _extract_footnotes(xml_bytes: bytes, styles_bytes: bytes | None = None,
                       counter: list | None = None) -> dict[str, str]:
    """Map footnote id -> text (skipping separator/continuation stubs)."""
    dom = defusedxml.minidom.parseString(xml_bytes)
    concealed = (hidden_docx.concealed_run_nodes(dom, styles_bytes)
                 if hidden_docx else None)
    notes = {}
    for fn in dom.getElementsByTagName("w:footnote"):
        if fn.getAttribute("w:type") in ("separator", "continuationSeparator"):
            continue
        fn_id = fn.getAttribute("w:id")
        parts = []
        for p in fn.getElementsByTagName("w:p"):
            text = _para_text(p, footnote_refs=[], concealed=concealed,
                              counter=counter).strip()
            if text:
                parts.append(text)
        if fn_id and parts:
            notes[fn_id] = " ".join(parts)
    return notes


def _list_markers(paras, numbering, styles, synthesize: bool) -> list:
    """The automatic list marker of each paragraph, or None.

    Counters advance in document order, so this must see every body
    paragraph exactly once.  Nothing is synthesized when the draft carries
    its own literal ¶ markers.
    """
    markers = []
    for p in paras:
        marker = None
        if synthesize:
            num_pr = _para_num_pr(p, styles)
            if num_pr:
                marker = numbering.marker(*num_pr)
        markers.append(marker)
    return markers


# A literal marker at the start of a paragraph: "[¶ 12]", "¶12".
_LITERAL_PARA_NUMBER_RE = re.compile(r"^\[?¶\s*(\d+)")
# A synthesized marker that is a bare number: "[¶12]", "12.", "12)".  "I.",
# "A." and "(a)" are outline markers, not paragraph numbers.
_MARKER_NUMBER_RE = re.compile(r"^\[?¶?\s*(\d+)\s*[\].)]?$")


def paragraph_numbers(dom, numbering_bytes: bytes | None = None,
                      styles_bytes: bytes | None = None) -> list:
    """``[(w:p, number | None)]`` for every body paragraph of ``dom``.

    ``number`` is the paragraph number the extracted markdown shows at the
    start of that paragraph: a literal ¶ marker in the text, or the one
    reconstructed from Word's automatic numbering.  Headings, block quotes,
    caption lines and anything else without a number of its own get None.
    apply_edits.py uses this so an edit's "para" means the ¶ a reader sees,
    using the same numbering rules as extract().
    """
    paras = _body_paragraphs(dom)
    texts = [_para_text(p, []) for p in paras]
    literal = sum(1 for t in texts
                  if _LITERAL_PARA_MARKER_RE.match(t.lstrip()))
    styles = _parse_styles(styles_bytes)
    markers = _list_markers(paras, _Numbering(numbering_bytes), styles,
                            literal < 3)
    out = []
    for p, text, marker in zip(paras, texts, markers):
        number = None
        m = _LITERAL_PARA_NUMBER_RE.match(text.lstrip())
        if m:
            number = int(m.group(1))
        elif marker and _para_structure(p, styles)[0] != "heading":
            m = _MARKER_NUMBER_RE.match(marker.strip())
            if m:
                number = int(m.group(1))
        out.append((p, number))
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def extract(docx_path: Path) -> tuple[str, dict]:
    """Extract markdown text from a .docx.  Returns (markdown, summary)."""
    with zipfile.ZipFile(docx_path) as zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            raise ValueError("no word/document.xml — not a .docx?")
        doc_bytes = zf.read("word/document.xml")
        numbering_bytes = (zf.read("word/numbering.xml")
                           if "word/numbering.xml" in names else None)
        footnotes_bytes = (zf.read("word/footnotes.xml")
                           if "word/footnotes.xml" in names else None)
        styles_bytes = (zf.read("word/styles.xml")
                        if "word/styles.xml" in names else None)

    dom = defusedxml.minidom.parseString(doc_bytes)
    paras = _body_paragraphs(dom)

    # Extract raw text first; synthesize numbering only when the draft has
    # no literal ¶ markers of its own.
    footnote_refs: list[str] = []
    extracted: list[tuple[object, str]] = []
    literal_markers = 0
    # Text that does not show on the printed page is not part of the draft.
    concealed = (hidden_docx.concealed_run_nodes(dom, styles_bytes)
                 if hidden_docx else None)
    left_out: list[int] = []   # length of each concealed passage left out
    for p in paras:
        text = _para_text(p, footnote_refs, concealed, left_out)
        if _LITERAL_PARA_MARKER_RE.match(text.lstrip()):
            literal_markers += 1
        extracted.append((p, text))

    numbering = _Numbering(numbering_bytes)
    styles = _parse_styles(styles_bytes)
    synthesize = literal_markers < 3

    # Classify every paragraph.  An auto-numbered heading has no text of its
    # own (its "I" or "A" is the list marker), so empty paragraphs are
    # classified too.  An indented paragraph counts only when it has text,
    # and one opening with a literal ¶ marker is body text whatever its
    # indent.
    kinds: list[tuple[str | None, int]] = []
    for p, text in extracted:
        kind = _para_structure(p, styles)
        if kind[0] == "indent" and (
                not text.strip()
                or _LITERAL_PARA_MARKER_RE.match(text.lstrip())):
            kind = (None, 0)
        kinds.append(kind)
    # Indentation means quoting only where it sets a paragraph off from the
    # body.  If most of the document is indented, that is its base layout.
    with_text = sum(1 for _p, text in extracted if text.strip())
    indented = sum(1 for kind, _lvl in kinds if kind == "indent")
    indent_is_quote = indented * 2 < with_text

    markers = _list_markers([p for p, _text in extracted], numbering, styles,
                            synthesize)

    lines = []
    synthesized = 0
    headings = 0
    block_quotes = 0
    for (p, text), (kind, level), marker in zip(extracted, kinds, markers):
        # A numbered heading ("I.", "A.") is not a paragraph number.
        if marker and kind != "heading":
            synthesized += 1
        if marker:
            text = f"{marker} {text.lstrip()}"
        if not text.strip():
            continue
        if kind == "heading":
            lines.append(_mark_heading(text, level))
            headings += 1
        elif kind == "quote" or (kind == "indent" and indent_is_quote):
            lines.append(_mark_quote(text))
            block_quotes += 1
        else:
            lines.append(text.rstrip())

    footnotes = (_extract_footnotes(footnotes_bytes, styles_bytes, left_out)
                 if footnotes_bytes else {})
    body = "\n\n".join(lines)
    used = [fid for fid in footnote_refs if fid in footnotes]
    if used:
        defs = "\n".join(f"[^{fid}]: {footnotes[fid]}" for fid in used)
        body = f"{body}\n\n---\n\n{defs}"

    summary = {
        "paragraphs": len(lines),
        "footnotes": len(used),
        "literal_para_markers": literal_markers,
        "synthesized_numbering": synthesized,
        "headings": headings,
        "block_quotes": block_quotes,
        "tracked_insertions": len(dom.getElementsByTagName("w:ins")),
        "tracked_deletions": len(dom.getElementsByTagName("w:del")),
        "concealed_scan": hidden_docx is not None,
        "concealed_runs": len(left_out),
        "concealed_chars": sum(left_out),
    }
    return body + "\n", summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract markdown text from a .docx draft")
    parser.add_argument("--input", required=True, help="path to .docx")
    parser.add_argument("--output", help="markdown output path (default: stdout)")
    args = parser.parse_args()

    docx_path = Path(args.input)
    if not docx_path.is_file():
        print(f"error: {docx_path} not found", file=sys.stderr)
        return 2
    try:
        markdown, summary = extract(docx_path)
    except (zipfile.BadZipFile, ValueError, KeyError) as exc:
        print(f"error: cannot extract {docx_path}: {exc}", file=sys.stderr)
        return 2

    if args.output:
        Path(args.output).write_text(markdown, encoding="utf-8")
    else:
        sys.stdout.write(markdown)

    tracked = summary["tracked_insertions"] + summary["tracked_deletions"]
    tracked_note = (f"; input has {summary['tracked_insertions']} tracked "
                    f"insertions / {summary['tracked_deletions']} deletions "
                    f"(extracted as-accepted)" if tracked else "")
    print(f"extracted {summary['paragraphs']} paragraphs, "
          f"{summary['footnotes']} footnotes "
          f"({summary['literal_para_markers']} literal ¶ markers, "
          f"{summary['synthesized_numbering']} numbers synthesized; "
          f"{summary['headings']} headings, "
          f"{summary['block_quotes']} block quotes marked)"
          f"{tracked_note}", file=sys.stderr)
    if summary["concealed_runs"]:
        print(f"CONCEALED TEXT: {summary['concealed_chars']} characters in "
              f"{summary['concealed_runs']} run(s) do not show on the printed "
              f"page and were left out of the extraction. Run hidden_scan.py "
              f"on the draft and report the finding; do not go looking for "
              f"the text.", file=sys.stderr)
    elif not summary["concealed_scan"]:
        print("note: hidden_docx.py is unavailable; the draft was not checked "
              "for concealed text.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
