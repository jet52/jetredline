#!/usr/bin/env python3
"""Batch edit helper for JetRedline.

Applies a JSON array of edits (tracked deletions + insertions + comments)
directly to a .docx file, producing a new .docx with tracked changes.

Operates on the ZIP archive directly — no unpack/pack pipeline, no dependency
on the docx plugin.  Serializes all XML as UTF-8 with standalone="yes" and
preserves original ZIP entry metadata, producing files Word opens cleanly.

Requires only defusedxml beyond the standard library.

Usage:
    python apply_edits.py --input <original.docx> --edits <edits.json> \
        --output <output.docx> [--author "Claude"] [--normalize-nbsp]
    python apply_edits.py --count-nbsp <draft.md>

    --edits takes one or more files; they are applied in the order given, as
    one run.  Each result then carries "source" (the file) and "source_index"
    (the edit's position in that file) beside the run-wide "edit_index".

Edits JSON format:
    [
        {
            "type": "replace",
            "para": 3,
            "old": "exact text to delete",
            "new": "replacement text",
            "comment": "optional explanation"
        },
        {
            "type": "comment",
            "para": 5,
            "anchor": "text to attach comment to",
            "comment": "the comment text"
        },
        {
            "type": "hyperlink",
            "para": 5,
            "anchor": "454 N.W.2d 732",
            "url": "https://www.ndcourts.gov/..."
        }
    ]

"para" (every edit type):
    - The paragraph number a reader sees: the N of "[¶N]" at the start of
      the paragraph in the markdown extract_text.py produced (a literal ¶
      marker, or Word's automatic paragraph numbering).  It is NOT a count
      of Word paragraphs from the top of the file.
    - ¶ N covers the numbered paragraph and everything up to the next
      numbered paragraph: a block quote or a heading that follows ¶ 12
      belongs to "para": 12.
    - Omit "para" for text with no ¶ of its own (caption, counsel lines,
      anything before ¶ 1) and for a draft with no paragraph numbers.  The
      text is then searched for in the whole document.
    - "para" is where to look first, never a licence to guess.  If the text
      is not in that paragraph but occurs in exactly one other, the edit is
      applied there and the result says so ("message", "para_found").  If it
      occurs in several paragraphs and none is the one named, the edit FAILS:
      correct "para" or lengthen the span.  It is never applied to the first
      paragraph that happens to contain it.
    - A draft with no paragraph numbers at all keeps the old meaning as a
      fallback: "para" is tried as the 1-indexed Word paragraph.

For "replace" edits:
    - "old" is the exact text to find and mark as deleted.  Use the shortest
      span that is unique within its paragraph — the deletion and insertion
      are exactly this wide, so extra context widens the redline.  If the span
      repeats, the first hit is edited and "matches" is reported.
      Never include extract_text.py's structure markers ("# " before a
      heading, "> " before a block-quote line): they are not in the .docx.
      A leading marker copied by mistake is stripped from "old", "new" and
      a comment's "anchor" when the text as written matches no paragraph.
    - "new" is the replacement text to insert.
    - "comment" is an optional explanation attached to the change.  Omit it
      when the diff speaks for itself.

Typographic normalization:
    --normalize-nbsp replaces the ordinary space after each ¶/§ with U+00A0
    WITHOUT tracked changes, so it adds no change bars.  Off by default; the
    count is reported as "nbsp_normalized" and must be disclosed to the user.
    It skips the space after the ¶ of an N.D.R.App.P. 30 record cite
    (R45:12:¶ 15): the rule takes no space there, so the fix is deletion, not
    a nonbreaking space.  Those are counted as "nbsp_skipped_record_cites".
    --count-nbsp <file> prints {"case_law": N, "record_cites": M} for the
    extracted draft text, for the report-only disposition.

For "comment" edits:
    - "anchor" is the text the comment attaches to.
    - "comment" is the comment text.

For "hyperlink" edits:
    - "anchor" is the existing text to turn into a clickable link.
    - "url" is the link target (external).
    - This is NOT a tracked change — it wraps existing text in a hyperlink
      (formatting overlay).  Only plain runs that are direct children of the
      paragraph are linked; text already inside a hyperlink or a tracked
      change is skipped.

Exit codes:
    0  — success
    1  — one or more edits failed to apply (error JSON on stdout)
    2  — argument/setup error
"""

import argparse
import html
import json
import random
import re
import sys
import unicodedata
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import defusedxml.minidom


# ---------------------------------------------------------------------------
# Comment XML templates (minimal namespace declarations)
# ---------------------------------------------------------------------------

_COMMENTS_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:comments'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ' xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"'
    ' xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml"'
    ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    ' mc:Ignorable="w14 w15">'
    '</w:comments>'
)

_COMMENTS_EXT_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w15:commentsEx'
    ' xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml"'
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    ' mc:Ignorable="w15">'
    '</w15:commentsEx>'
)

_COMMENTS_IDS_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w16cid:commentsIds'
    ' xmlns:w16cid="http://schemas.microsoft.com/office/word/2016/wordml/cid"'
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    ' mc:Ignorable="w16cid">'
    '</w16cid:commentsIds>'
)

_COMMENTS_EXTENSIBLE_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w16cex:commentsExtensible'
    ' xmlns:w16cex="http://schemas.microsoft.com/office/word/2018/wordml/cex"'
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
    ' mc:Ignorable="w16cex">'
    '</w16cex:commentsExtensible>'
)

_PEOPLE_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w15:people'
    ' xmlns:w15="http://schemas.microsoft.com/office/word/2012/wordml">'
    '</w15:people>'
)


# ---------------------------------------------------------------------------
# DOM utilities (inlined from docx plugin's XMLEditor)
# ---------------------------------------------------------------------------

def _get_root_namespaces(dom):
    """Extract xmlns declarations from the document root element."""
    root = dom.documentElement
    parts = []
    if root and root.attributes:
        for i in range(root.attributes.length):
            attr = root.attributes.item(i)
            if attr.name.startswith("xmlns"):
                parts.append(f'{attr.name}="{attr.value}"')
    return " ".join(parts)


def parse_fragment(dom, xml_content):
    """Parse an XML fragment in the document's namespace context.

    Returns list of element nodes imported into the document.
    """
    ns_decl = _get_root_namespaces(dom)
    wrapper = f"<root {ns_decl}>{xml_content}</root>"
    frag_doc = defusedxml.minidom.parseString(wrapper)
    nodes = [
        dom.importNode(child, deep=True)
        for child in frag_doc.documentElement.childNodes
        if child.nodeType == child.ELEMENT_NODE
    ]
    assert nodes, f"Fragment must contain at least one element: {xml_content[:80]}"
    return nodes


def dom_insert_before(dom, ref_elem, xml_content):
    """Insert parsed XML content before ref_elem. Returns inserted elements."""
    parent = ref_elem.parentNode
    nodes = parse_fragment(dom, xml_content)
    for node in nodes:
        parent.insertBefore(node, ref_elem)
    return nodes


def dom_insert_after(dom, ref_elem, xml_content):
    """Insert parsed XML content after ref_elem. Returns inserted elements."""
    parent = ref_elem.parentNode
    nxt = ref_elem.nextSibling
    nodes = parse_fragment(dom, xml_content)
    for node in nodes:
        if nxt:
            parent.insertBefore(node, nxt)
        else:
            parent.appendChild(node)
    return nodes


# ---------------------------------------------------------------------------
# ZIP I/O — read from original, write preserving metadata
# ---------------------------------------------------------------------------

def serialize_dom_utf8(dom):
    """Serialize DOM to UTF-8 bytes with standalone='yes' declaration.

    minidom.toxml(encoding="UTF-8") produces:
        <?xml version="1.0" encoding="UTF-8"?>
    Word requires standalone="yes", so we patch the declaration.
    """
    raw = dom.toxml(encoding="UTF-8")
    raw = raw.replace(
        b'<?xml version="1.0" encoding="UTF-8"?>',
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        1,
    )
    return raw


def _windows_zipinfo(name):
    """Create a ZipInfo with Windows-compatible metadata for new entries."""
    info = zipfile.ZipInfo(name)
    info.create_system = 0   # MS-DOS
    info.create_version = 45
    info.extract_version = 20
    info.external_attr = 0
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def build_output_zip(input_path, output_path, modified, added):
    """Build output .docx by copying original entries, replacing modified ones.

    Args:
        input_path: Path to original .docx
        output_path: Path for output .docx
        modified: {entry_name: bytes} for entries to replace in-place
        added: {entry_name: bytes} for new entries not in original
    """
    with zipfile.ZipFile(input_path, 'r') as zin:
        with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename in modified:
                    # Preserve original ZipInfo metadata (create_system,
                    # external_attr, etc.) — only replace content
                    new_info = zipfile.ZipInfo(item.filename)
                    new_info.create_system = item.create_system
                    new_info.create_version = item.create_version
                    new_info.extract_version = item.extract_version
                    new_info.flag_bits = item.flag_bits
                    new_info.external_attr = item.external_attr
                    new_info.compress_type = zipfile.ZIP_DEFLATED
                    zout.writestr(new_info, modified[item.filename])
                else:
                    zout.writestr(item, zin.read(item.filename))

            # Add new entries (comment files, people.xml if absent)
            existing = {item.filename for item in zin.infolist()}
            for name, data in added.items():
                if name not in existing:
                    zout.writestr(_windows_zipinfo(name), data)


# ---------------------------------------------------------------------------
# Tracked-change IDs and hex ID generation
# ---------------------------------------------------------------------------

_ID_TAGS = (
    "w:del", "w:ins", "w:commentRangeStart", "w:commentRangeEnd",
    "w:bookmarkStart", "w:bookmarkEnd", "w:commentReference",
    "w:rPrChange", "w:pPrChange", "w:sectPrChange",
    "w:tblPrChange", "w:trPrChange", "w:tcPrChange", "w:tblGridChange",
)


def make_id_generator(dom):
    """Return a callable that yields sequential unique w:id values."""
    max_id = 0
    for tag in _ID_TAGS:
        for elem in dom.getElementsByTagName(tag):
            try:
                max_id = max(max_id, int(elem.getAttribute("w:id")))
            except (ValueError, TypeError):
                pass

    def next_id():
        nonlocal max_id
        max_id += 1
        return max_id

    return next_id


def _generate_hex_id():
    """Generate a random 8-character uppercase hex ID."""
    return f"{random.randint(0, 0xFFFFFFFF):08X}"


# ---------------------------------------------------------------------------
# People.xml
# ---------------------------------------------------------------------------

def ensure_people_xml(existing_bytes, author):
    """Create or update people.xml DOM with the author entry.

    Args:
        existing_bytes: bytes of existing people.xml from ZIP, or None
        author: author name string

    Returns:
        (dom, modified) — the people.xml DOM and whether it was changed
    """
    escaped = _escape_xml(author)

    if existing_bytes:
        pdom = defusedxml.minidom.parseString(existing_bytes)
        for tag in ("w15:person", "w:person"):
            for p in pdom.getElementsByTagName(tag):
                a = (
                    p.getAttribute("w15:author")
                    or p.getAttribute("w:author")
                )
                if a == author:
                    return pdom, False  # Already present
        # Author not found — append
        root = pdom.documentElement
        person_xml = (
            f'<w15:person w15:author="{escaped}">'
            f'<w15:presenceInfo w15:providerId="None"'
            f' w15:userId="{escaped}"/>'
            f'</w15:person>'
        )
        for node in parse_fragment(pdom, person_xml):
            root.appendChild(node)
        return pdom, True
    else:
        pdom = defusedxml.minidom.parseString(_PEOPLE_TEMPLATE)
        root = pdom.documentElement
        person_xml = (
            f'<w15:person w15:author="{escaped}">'
            f'<w15:presenceInfo w15:providerId="None"'
            f' w15:userId="{escaped}"/>'
            f'</w15:person>'
        )
        for node in parse_fragment(pdom, person_xml):
            root.appendChild(node)
        return pdom, True


# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

def get_paragraph_text(para_elem):
    """Extract concatenated text from all w:t and w:delText elements."""
    texts = []
    for tag_name in ("w:t", "w:delText"):
        for t in para_elem.getElementsByTagName(tag_name):
            for child in t.childNodes:
                if child.nodeType == child.TEXT_NODE:
                    texts.append(child.data)
    return "".join(texts)


def get_run_text(run_elem):
    """Extract text from w:t elements in a single run."""
    texts = []
    for t in run_elem.getElementsByTagName("w:t"):
        for child in t.childNodes:
            if child.nodeType == child.TEXT_NODE:
                texts.append(child.data)
    return "".join(texts)


class ParagraphMap:
    """¶ number -> the w:p elements a reader would call that paragraph.

    Built with extract_text.paragraph_numbers(), so "para" in an edit means
    the number shown in the extracted markdown.  A numbered paragraph owns
    every w:p up to the next numbered one (its block quotes, a heading that
    follows it).  A number can occur more than once (a memo whose numbered
    lists restart), so each number maps to a list of regions.
    """

    def __init__(self, dom, zip_entries):
        self.regions = {}     # number -> [[w:p, ...], ...]
        self._number_of = {}  # id(w:p) -> number
        try:
            import extract_text
            pairs = extract_text.paragraph_numbers(
                dom, zip_entries.get("word/numbering.xml"),
                zip_entries.get("word/styles.xml"))
        except Exception:     # no map: callers fall back to Word-paragraph order
            return
        region = None
        current = None
        for para, number in pairs:
            if number is not None:
                current = number
                region = []
                self.regions.setdefault(number, []).append(region)
            if region is not None:
                region.append(para)
                self._number_of[id(para)] = current

    def number_of(self, para):
        return self._number_of.get(id(para))


# Set by main() once the document is parsed.  None (a caller that never set
# it) or a map with no numbered paragraphs means "para" is tried as a
# 1-indexed Word paragraph, as before paragraph numbers were understood.
_PARA_MAP = None


def set_paragraph_map(dom, zip_entries):
    global _PARA_MAP
    _PARA_MAP = ParagraphMap(dom, zip_entries)
    return _PARA_MAP


def _as_int(value):
    try:
        return int(str(value).strip().lstrip("¶").strip())
    except (TypeError, ValueError):
        return None


def _body_paragraph_list(dom):
    body = dom.getElementsByTagName("w:body")
    return list(body[0].getElementsByTagName("w:p")) if body else []


def find_paragraph_by_number(dom, para_num):
    """The paragraph an edit's "para" names: the first w:p of ¶ para_num.

    In a draft with no paragraph numbers, the para_num-th w:p (1-indexed).
    """
    para_num = _as_int(para_num)
    if para_num is None:
        return None
    if _PARA_MAP is not None and _PARA_MAP.regions:
        regions = _PARA_MAP.regions.get(para_num)
        return regions[0][0] if regions else None
    paragraphs = _body_paragraph_list(dom)
    if para_num < 1 or para_num > len(paragraphs):
        return None
    return paragraphs[para_num - 1]


def resolve_paragraph(dom, text, para_num=None):
    """Find the paragraph an edit means.  Returns (paragraph, note, error).

    ``para_num`` is tried first (see "para" in the module docstring).  When
    the text is not there, a whole-document search is accepted only if it
    finds exactly one paragraph; ``note`` then says where the edit went.
    Several candidates with none of them the paragraph named is an ``error``:
    a tracked change in the wrong paragraph is worse than a reported failure.
    Text found nowhere returns (None, None, None).
    """
    paragraphs = _body_paragraph_list(dom)
    wanted = _as_int(para_num)
    if not text:
        return (find_paragraph_by_number(dom, wanted)
                if wanted is not None else None), None, None
    norm_text = _normalize_for_search(text)

    def has(p):
        return norm_text in _normalize_for_search(get_paragraph_text(p))

    numbered = _PARA_MAP is not None and bool(_PARA_MAP.regions)
    if wanted is not None:
        if numbered:
            for region in _PARA_MAP.regions.get(wanted, []):
                for p in region:
                    if has(p):
                        return p, None, None
        elif 1 <= wanted <= len(paragraphs) and has(paragraphs[wanted - 1]):
            return paragraphs[wanted - 1], None, None

    hits = [p for p in paragraphs if has(p)]
    if not hits:
        return None, None, None
    if len(hits) == 1:
        note = None
        if wanted is not None and numbered:
            found = _PARA_MAP.number_of(hits[0])
            where = f"¶ {found}" if found is not None else "an unnumbered paragraph"
            note = (f"not in ¶ {wanted}; applied to the only paragraph "
                    f"containing it ({where})")
        return hits[0], note, None
    where = (f"none of them in ¶ {wanted}" if wanted is not None
             else 'no "para" was given')
    return None, None, (
        f"text occurs in {len(hits)} paragraphs and {where}; correct "
        f'"para" or lengthen the span: {text[:80]}')


def find_paragraph_containing(dom, text, para_num=None):
    """Find a paragraph containing the given text.

    Uses normalized matching (NBSP→space, NFC, HTML entity decoding)
    to handle mismatches between edit JSON and extracted XML text.
    If para_num is provided, tries that paragraph first, then scans all.
    """
    body = dom.getElementsByTagName("w:body")
    if not body:
        return None
    paragraphs = list(body[0].getElementsByTagName("w:p"))
    norm_text = _normalize_for_search(text)

    if para_num is not None and 1 <= para_num <= len(paragraphs):
        p = paragraphs[para_num - 1]
        if norm_text in _normalize_for_search(get_paragraph_text(p)):
            return p

    for p in paragraphs:
        if norm_text in _normalize_for_search(get_paragraph_text(p)):
            return p
    return None


# ---------------------------------------------------------------------------
# XML escaping
# ---------------------------------------------------------------------------

def _escape_xml(text):
    """Escape text for XML content, preserving Unicode."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _normalize_for_search(text):
    """Normalize text for fuzzy matching.

    Handles mismatches between edit JSON text and extracted XML text:
    - HTML entities (&#x2019; → ') — Claude may carry these from raw XML
    - NFC normalization — compose combining sequences
    - Non-breaking spaces (U+00A0, U+202F) → regular space
    - Curly quotes and apostrophes → straight ones, so an edit typed with
      straight quotes finds text the draft sets in smart quotes (and the
      reverse)

    The NBSP and quote foldings are 1:1, so character offsets remain valid
    for mapping back to the original un-normalized text.
    """
    text = html.unescape(text)
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\xa0", " ")    # NBSP → space
    text = text.replace("\u202f", " ")  # narrow NBSP → space
    return text.translate(_QUOTE_FOLD)


# ‘ ’ ‚ ‛ → '   and   “ ” „ ‟ → "
_QUOTE_FOLD = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
})


# ---------------------------------------------------------------------------
# Extraction markers
# ---------------------------------------------------------------------------

# extract_text.py marks structure in the markdown it hands the model: "# I"
# for a heading paragraph, "> " before a block-quote paragraph.  The markers
# are not in the .docx, so search text copied with one would never match.
_MD_MARKER_RE = re.compile(r"^(#{1,6}|>)[ \t]+(?=\S)")


def _strip_extraction_markers(dom, edit):
    """Return ``edit`` with a copied extraction marker removed, if any.

    A leading marker is stripped from "old" / "anchor" only when the text as
    written matches no paragraph, so a draft that really contains "> " or
    "# " at that spot is left alone.  When "old" lost a marker, the same
    marker is dropped from "new" so it is not inserted into the document.
    """
    cleaned = None
    for key in ("old", "anchor"):
        text = edit.get(key)
        if not isinstance(text, str):
            continue
        m = _MD_MARKER_RE.match(text)
        if not m or find_paragraph_containing(dom, text) is not None:
            continue
        if cleaned is None:
            cleaned = dict(edit)
        cleaned[key] = text[m.end():]
        new = edit.get("new")
        if key == "old" and isinstance(new, str) and new.startswith(m.group(0)):
            cleaned["new"] = new[m.end():]
    return cleaned if cleaned is not None else edit


# ---------------------------------------------------------------------------
# Nonbreaking-space normalization (untracked)
# ---------------------------------------------------------------------------

# One or two ¶/§ symbols followed by a single ordinary space.
_NBSP_AFTER_SYMBOL = re.compile("[¶§]{1,2}( )")

# A record cite under N.D.R.App.P. 30(b)(1) takes NO space after the ¶
# (R156:12:¶3).  A drafter's R45:12:¶ 15 is wrong, and giving it a
# nonbreaking space would entrench the error: the fix is deletion.  Group 1 is
# the space (ordinary or nonbreaking) after the ¶.  The case prefix of a
# multi-record cite (54-2020-CV-00012 R19:2, CV-0012 R19:2) precedes the R and
# does not matter here.
_RECORD_CITE_PILCROW_SPACE = re.compile(
    r"\bR\d+:\d+(?:[-\u2013]\d+)?:[ \u00a0]?¶{1,2}([ \u00a0])")

NBSP = " "


def nbsp_targets(text):
    """Classify the spaces after ¶/§ in text.

    Returns (case_law, record_cites): case_law is the offsets of ordinary
    spaces that should become U+00A0; record_cites is the offsets of spaces
    (ordinary or nonbreaking) after the ¶ of a Rule 30 record cite, which
    should be deleted instead.  Offsets point at the space itself.
    """
    record = [m.start(1) for m in _RECORD_CITE_PILCROW_SPACE.finditer(text)]
    skip = set(record)
    case_law = [m.start(1) for m in _NBSP_AFTER_SYMBOL.finditer(text)
                if m.start(1) not in skip]
    return case_law, record


def _text_node_data(elem):
    """Concatenated character data of an element's direct text children."""
    return "".join(
        c.data for c in elem.childNodes if c.nodeType == c.TEXT_NODE
    )


def normalize_nbsp(dom):
    """Replace the ordinary space after ¶/§ with U+00A0, without tracking.

    This is a typographic normalization, not an edit: it produces no w:ins or
    w:del markup and no change bars.  Callers must disclose that it ran.

    Works over each paragraph's concatenated w:t text so a symbol and its
    following space may sit in different runs.  Deleted text lives in
    w:delText, which getElementsByTagName("w:t") does not return, so struck
    text is left as the author wrote it.  Text inside w:ins is normalized —
    an insertion this run just made should follow the same convention.

    The substitution is one character for one character, so offsets computed
    over the concatenated text stay valid while replacing.  An already-correct
    U+00A0 does not match the pattern, making this idempotent.

    The space after the ¶ of a Rule 30 record cite (R45:12:¶ 15) is left
    alone: the rule takes no space there, so the fix is deletion, which is
    reported, never applied silently.

    Returns (replaced, record_cite_spaces_skipped).
    """
    replaced = 0
    skipped = 0
    for para in dom.getElementsByTagName("w:p"):
        spans = []       # [element, text, start, end]
        offset = 0
        for t in para.getElementsByTagName("w:t"):
            data = _text_node_data(t)
            if data:
                spans.append([t, data, offset, offset + len(data)])
                offset += len(data)
        if not spans:
            continue

        full = "".join(s[1] for s in spans)
        positions, record = nbsp_targets(full)
        skipped += len(record)
        if not positions:
            continue

        # Group absolute positions by the w:t that holds them, so each element
        # is rewritten once.
        pending = {}
        for pos in positions:
            for idx, (_elem, _data, start, end) in enumerate(spans):
                if start <= pos < end:
                    pending.setdefault(idx, []).append(pos - start)
                    break

        for idx, local_positions in pending.items():
            elem, data = spans[idx][0], spans[idx][1]
            chars = list(data)
            for lp in local_positions:
                chars[lp] = NBSP
                replaced += 1
            new_data = "".join(chars)
            for child in list(elem.childNodes):
                elem.removeChild(child)
            elem.appendChild(dom.createTextNode(new_data))
            spans[idx][1] = new_data

    return replaced, skipped


def count_nbsp_main(argv):
    """--count-nbsp <file>: classify ¶/§ spaces in extracted draft text."""
    parser = argparse.ArgumentParser(
        prog="apply_edits.py --count-nbsp",
        description=(
            "Count the spaces after ¶/§ in a text file (the extracted "
            "draft markdown): case_law = ordinary spaces that should be "
            "nonbreaking; record_cites = spaces after the ¶ of an "
            "N.D.R.App.P. 30 record cite, which take no space at all."
        ),
    )
    parser.add_argument("path")
    args = parser.parse_args(argv)
    try:
        text = Path(args.path).read_text(encoding="utf-8")
    except OSError as e:
        _die(f"Cannot read {args.path}: {e}")
    case_law, record = nbsp_targets(text)
    print(json.dumps({"case_law": len(case_law),
                      "record_cites": len(record)}))


# ---------------------------------------------------------------------------
# CommentWriter — self-contained comment injection (in-memory)
# ---------------------------------------------------------------------------

class CommentWriter:
    """Writes Word-compatible comments to in-memory .docx XML structures.

    Manages all 4 comment metadata files (comments.xml, commentsExtended.xml,
    commentsIds.xml, commentsExtensible.xml), relationships, content types,
    and document.xml range markers.  Operates on DOMs and byte buffers —
    no filesystem access.
    """

    _CONTENT_TYPES = {
        "/word/comments.xml":
            "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.comments+xml",
        "/word/commentsExtended.xml":
            "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.commentsExtended+xml",
        "/word/commentsIds.xml":
            "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.commentsIds+xml",
        "/word/commentsExtensible.xml":
            "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.commentsExtensible+xml",
        "/word/people.xml":
            "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.people+xml",
    }

    _RELATIONSHIPS = {
        "comments.xml":
            "http://schemas.openxmlformats.org/officeDocument"
            "/2006/relationships/comments",
        "commentsExtended.xml":
            "http://schemas.microsoft.com/office"
            "/2011/relationships/commentsExtended",
        "commentsIds.xml":
            "http://schemas.microsoft.com/office"
            "/2016/09/relationships/commentsIds",
        "commentsExtensible.xml":
            "http://schemas.microsoft.com/office"
            "/2018/08/relationships/commentsExtensible",
        "people.xml":
            "http://schemas.microsoft.com/office"
            "/2011/relationships/people",
    }

    def __init__(self, zip_entries, rels_dom, ct_dom, author, timestamp,
                 rel_id_gen):
        """Initialize comment writer with in-memory ZIP data.

        Args:
            zip_entries: {zip_name: bytes} of existing ZIP entries
            rels_dom: DOM for word/_rels/document.xml.rels (modified in place)
            ct_dom: DOM for [Content_Types].xml (modified in place)
            author: author name for comments
            timestamp: ISO timestamp string
            rel_id_gen: shared callable yielding fresh rId strings (must be
                the same generator used for hyperlink relationships)
        """
        self._zip_entries = zip_entries
        self._rels_dom = rels_dom
        self._ct_dom = ct_dom
        self._rel_id_gen = rel_id_gen
        self.author = author
        self.timestamp = timestamp
        self.initials = (
            "".join(c for c in author if c.isupper()) or author[:1]
        )
        self._comments_dom = None
        self._extended_dom = None
        self._ids_dom = None
        self._extensible_dom = None
        self._setup_done = False
        self._dirty = False

    def add_comment(self, comment_id, text, dom, start_elem, end_elem):
        """Add a comment spanning from start_elem to end_elem.

        Writes comment metadata to the 4 comment XML DOMs and inserts
        commentRangeStart/End/Reference markers into the document.xml DOM.

        Args:
            comment_id: Unique integer ID for this comment.
            text: The comment text.
            dom: The document.xml DOM (for inserting markers).
            start_elem: DOM element to place commentRangeStart before.
            end_elem: DOM element to place commentRangeEnd after.
        """
        self._ensure_setup()
        self._dirty = True

        para_id = _generate_hex_id()
        durable_id = _generate_hex_id()

        # Comment metadata files
        self._add_to_comments(comment_id, text, para_id)
        self._add_to_extended(para_id)
        self._add_to_ids(para_id, durable_id)
        self._add_to_extensible(durable_id)

        # Document.xml markers
        self._insert_markers(dom, comment_id, start_elem, end_elem)

    def get_entries(self):
        """Return {zip_name: bytes} for all comment metadata files."""
        if not self._dirty:
            return {}
        entries = {}
        for name, cdom in (
            ("word/comments.xml", self._comments_dom),
            ("word/commentsExtended.xml", self._extended_dom),
            ("word/commentsIds.xml", self._ids_dom),
            ("word/commentsExtensible.xml", self._extensible_dom),
        ):
            if cdom is not None:
                entries[name] = serialize_dom_utf8(cdom)
        return entries

    # -- Internal helpers --------------------------------------------------

    def _ensure_setup(self):
        """Load or create all comment XML DOMs; update rels + content types."""
        if self._setup_done:
            return
        self._comments_dom = self._load_or_create(
            "word/comments.xml", _COMMENTS_TEMPLATE
        )
        self._extended_dom = self._load_or_create(
            "word/commentsExtended.xml", _COMMENTS_EXT_TEMPLATE
        )
        self._ids_dom = self._load_or_create(
            "word/commentsIds.xml", _COMMENTS_IDS_TEMPLATE
        )
        self._extensible_dom = self._load_or_create(
            "word/commentsExtensible.xml", _COMMENTS_EXTENSIBLE_TEMPLATE
        )
        self._ensure_relationships()
        self._ensure_content_types()
        self._setup_done = True

    def _load_or_create(self, zip_name, template):
        """Load existing XML from ZIP entry or create from template."""
        if zip_name in self._zip_entries:
            return defusedxml.minidom.parseString(self._zip_entries[zip_name])
        return defusedxml.minidom.parseString(template)

    def _add_to_comments(self, comment_id, text, para_id):
        """Add w:comment entry to comments.xml."""
        escaped_text = _escape_xml(text)
        escaped_author = _escape_xml(self.author)
        escaped_initials = _escape_xml(self.initials)
        comment_xml = (
            f'<w:comment w:id="{comment_id}"'
            f' w:author="{escaped_author}"'
            f' w:date="{self.timestamp}"'
            f' w:initials="{escaped_initials}">'
            f'<w:p w14:paraId="{para_id}">'
            f'<w:pPr><w:pStyle w:val="CommentText"/></w:pPr>'
            f'<w:r><w:rPr>'
            f'<w:rStyle w:val="CommentReference"/>'
            f'</w:rPr><w:annotationRef/></w:r>'
            f'<w:r><w:t>{escaped_text}</w:t></w:r>'
            f'</w:p></w:comment>'
        )
        root = self._comments_dom.documentElement
        for node in parse_fragment(self._comments_dom, comment_xml):
            root.appendChild(node)

    def _add_to_extended(self, para_id):
        """Add w15:commentEx entry to commentsExtended.xml."""
        xml = (
            f'<w15:commentEx w15:paraId="{para_id}"'
            f' w15:paraIdParent="00000000" w15:done="0"/>'
        )
        root = self._extended_dom.documentElement
        for node in parse_fragment(self._extended_dom, xml):
            root.appendChild(node)

    def _add_to_ids(self, para_id, durable_id):
        """Add w16cid:commentId entry to commentsIds.xml."""
        xml = (
            f'<w16cid:commentId w16cid:paraId="{para_id}"'
            f' w16cid:durableId="{durable_id}"/>'
        )
        root = self._ids_dom.documentElement
        for node in parse_fragment(self._ids_dom, xml):
            root.appendChild(node)

    def _add_to_extensible(self, durable_id):
        """Add w16cex:commentExtensible entry to commentsExtensible.xml."""
        xml = (
            f'<w16cex:commentExtensible w16cex:durableId="{durable_id}"'
            f' w16cex:dateUtc="{self.timestamp}"/>'
        )
        root = self._extensible_dom.documentElement
        for node in parse_fragment(self._extensible_dom, xml):
            root.appendChild(node)

    def _insert_markers(self, dom, comment_id, start_elem, end_elem):
        """Insert commentRangeStart/End + commentReference into document DOM."""
        # Range start before the anchored content
        dom_insert_before(
            dom, start_elem,
            f'<w:commentRangeStart w:id="{comment_id}"/>',
        )
        # Range end after the anchored content
        end_nodes = dom_insert_after(
            dom, end_elem,
            f'<w:commentRangeEnd w:id="{comment_id}"/>',
        )
        # Comment reference run after the range end
        if end_nodes:
            dom_insert_after(
                dom, end_nodes[0],
                f'<w:r><w:rPr>'
                f'<w:rStyle w:val="CommentReference"/>'
                f'</w:rPr>'
                f'<w:commentReference w:id="{comment_id}"/></w:r>',
            )

    def _ensure_relationships(self):
        """Add relationship entries for comment + people files.

        Draws Ids from the shared rel-id generator so comment relationships
        can never collide with hyperlink relationships added in the same
        batch (a duplicate Relationship Id makes Word report the file as
        unreadable).
        """
        root = self._rels_dom.documentElement
        root_ns = root.namespaceURI or ""

        existing = set()
        for rel in self._rels_dom.getElementsByTagName("Relationship"):
            existing.add(rel.getAttribute("Type"))

        for target, rel_type in self._RELATIONSHIPS.items():
            if rel_type not in existing:
                elem = self._rels_dom.createElementNS(root_ns, "Relationship")
                elem.setAttribute("Id", self._rel_id_gen())
                elem.setAttribute("Type", rel_type)
                elem.setAttribute("Target", target)
                root.appendChild(elem)

    def _ensure_content_types(self):
        """Add Override entries for comment + people files."""
        root = self._ct_dom.documentElement
        root_ns = root.namespaceURI or ""

        existing = set()
        for override in self._ct_dom.getElementsByTagName("Override"):
            existing.add(override.getAttribute("PartName"))

        for part_name, content_type in self._CONTENT_TYPES.items():
            if part_name not in existing:
                elem = self._ct_dom.createElementNS(root_ns, "Override")
                elem.setAttribute("PartName", part_name)
                elem.setAttribute("ContentType", content_type)
                root.appendChild(elem)


# ---------------------------------------------------------------------------
# Tracked-change application
# ---------------------------------------------------------------------------

def apply_replace(dom, edit, edit_index, author, timestamp, next_id,
                  comment_writer):
    """Apply a replace edit: mark old text as deleted, insert new text.

    If the edit has a "comment" field and comment_writer is provided,
    the comment is applied inline.

    Returns a result dict.
    """
    old_text = edit["old"]
    new_text = edit["new"]
    para_num = edit.get("para")
    comment_text = edit.get("comment")

    para, _note, problem = resolve_paragraph(dom, old_text, para_num)
    if para is None:
        return {
            "edit_index": edit_index,
            "status": "error",
            "message": problem or
            f"Could not find paragraph containing: {old_text[:80]}..."
        }

    # Collect runs (w:r elements, including inside tracked changes and hyperlinks)
    runs = []
    for child in para.childNodes:
        if child.nodeType == child.ELEMENT_NODE:
            if child.tagName == "w:r":
                runs.append(child)
            elif child.tagName in ("w:ins", "w:del"):
                for r in child.getElementsByTagName("w:r"):
                    runs.append(r)
            elif child.tagName == "w:hyperlink":
                for r in child.getElementsByTagName("w:r"):
                    runs.append(r)

    # Build text map: (run, run_text, start_offset, end_offset)
    text_map = []
    offset = 0
    for run in runs:
        rt = get_run_text(run)
        if rt:
            text_map.append((run, rt, offset, offset + len(rt)))
            offset += len(rt)

    full_text = "".join(item[1] for item in text_map)

    # Try exact match first, then normalized match for NBSP/entity mismatches
    match_start = full_text.find(old_text)
    if match_start != -1:
        match_end = match_start + len(old_text)
        occurrences = full_text.count(old_text)
    else:
        norm_full = _normalize_for_search(full_text)
        norm_old = _normalize_for_search(old_text)
        match_start = norm_full.find(norm_old)
        if match_start == -1:
            return {
                "edit_index": edit_index,
                "status": "error",
                "message": f"Text not found in paragraph runs: {old_text[:80]}..."
            }
        match_end = match_start + len(norm_old)
        occurrences = norm_full.count(norm_old)

    # Identify affected runs with their overlap portions
    affected_runs = []
    for run, rt, r_start, r_end in text_map:
        if r_end <= match_start or r_start >= match_end:
            continue
        portion_start = max(0, match_start - r_start)
        portion_end = min(len(rt), match_end - r_start)
        affected_runs.append((run, rt, portion_start, portion_end))

    if not affected_runs:
        return {
            "edit_index": edit_index,
            "status": "error",
            "message": f"No runs overlap with matched text: {old_text[:80]}..."
        }

    # Don't double-wrap tracked changes.  Check every affected run BEFORE
    # mutating anything — bailing mid-loop would leave earlier runs already
    # split/removed while reporting "skipped" (document untouched).
    for run, _rt, _ps, _pe in affected_runs:
        if run.parentNode.tagName in ("w:del", "w:ins"):
            return {
                "edit_index": edit_index,
                "status": "skipped",
                "message": f"Run already has tracked changes, skipping: {old_text[:80]}..."
            }

    escaped_author = _escape_xml(author)
    first_change_elem = None
    last_change_elem = None

    for run, rt, portion_start, portion_end in affected_runs:
        before_text = rt[:portion_start]
        matched_text = rt[portion_start:portion_end]
        after_text = rt[portion_end:]

        parent = run.parentNode

        # Clone the run's formatting
        rPr_nodes = run.getElementsByTagName("w:rPr")
        rPr_xml = rPr_nodes[0].toxml() if rPr_nodes else ""

        # "Before" run: text preceding the match within this run
        if before_text:
            sp = ' xml:space="preserve"' if before_text != before_text.strip() else ""
            before_xml = (
                f'<w:r>{rPr_xml}'
                f'<w:t{sp}>{_escape_xml(before_text)}</w:t></w:r>'
            )
            dom_insert_before(dom, run, before_xml)

        # Deletion run: matched text wrapped in w:del
        del_id = next_id()
        sp_del = ' xml:space="preserve"' if matched_text != matched_text.strip() else ""
        del_xml = (
            f'<w:del w:id="{del_id}" w:author="{escaped_author}"'
            f' w:date="{timestamp}">'
            f'<w:r>{rPr_xml}'
            f'<w:delText{sp_del}>{_escape_xml(matched_text)}</w:delText>'
            f'</w:r></w:del>'
        )
        del_elems = dom_insert_before(dom, run, del_xml)

        if first_change_elem is None and del_elems:
            first_change_elem = del_elems[0]
        if del_elems:
            last_change_elem = del_elems[0]

        # "After" run: text following the match within this run
        if after_text:
            sp = ' xml:space="preserve"' if after_text != after_text.strip() else ""
            after_xml = (
                f'<w:r>{rPr_xml}'
                f'<w:t{sp}>{_escape_xml(after_text)}</w:t></w:r>'
            )
            dom_insert_before(dom, run, after_xml)

        # Remove the original run
        parent.removeChild(run)

    # Insert new text as a tracked insertion after the last deletion
    if last_change_elem is not None and new_text:
        ins_rPr_nodes = affected_runs[0][0].getElementsByTagName("w:rPr")
        ins_rPr_xml = ins_rPr_nodes[0].toxml() if ins_rPr_nodes else ""
        ins_id = next_id()
        sp_ins = ' xml:space="preserve"' if new_text != new_text.strip() else ""
        ins_xml = (
            f'<w:ins w:id="{ins_id}" w:author="{escaped_author}"'
            f' w:date="{timestamp}">'
            f'<w:r>{ins_rPr_xml}'
            f'<w:t{sp_ins}>{_escape_xml(new_text)}</w:t></w:r></w:ins>'
        )
        ins_elems = dom_insert_after(dom, last_change_elem, ins_xml)
        if ins_elems:
            last_change_elem = ins_elems[0]

    result = {"edit_index": edit_index, "status": "ok"}

    # Short "old" spans are preferred, but a span that repeats in its paragraph
    # silently edits the first hit.  Report it so the caller can lengthen it.
    if occurrences > 1:
        result["matches"] = occurrences
        result["message"] = (
            f'"old" occurs {occurrences} times in the paragraph; edited the '
            f"first. Lengthen it if a later occurrence was intended."
        )

    # Apply comment if requested
    if comment_text and comment_writer and first_change_elem:
        try:
            comment_writer.add_comment(
                comment_id=next_id(),
                text=comment_text,
                dom=dom,
                start_elem=first_change_elem,
                end_elem=last_change_elem,
            )
        except Exception as e:
            result["status"] = "partial"
            result["message"] = f"Edit applied but comment failed: {e}"

    return result


def apply_comment(dom, edit, edit_index, next_id, comment_writer):
    """Apply a comment-only edit."""
    anchor_text = edit.get("anchor", "")
    comment_text = edit["comment"]
    para_num = edit.get("para")

    para, _note, problem = resolve_paragraph(dom, anchor_text, para_num)
    if para is None and para_num and not problem:
        para = find_paragraph_by_number(dom, para_num)
    if para is None:
        return {
            "edit_index": edit_index,
            "status": "error",
            "message": problem or (
                f"Could not find paragraph for comment anchor: "
                f"{anchor_text[:80]}..."
            ),
        }

    # Find the run containing the anchor text (with normalized matching)
    anchor_run = None
    if anchor_text:
        norm_anchor = _normalize_for_search(anchor_text)
        for run in para.getElementsByTagName("w:r"):
            if norm_anchor in _normalize_for_search(get_run_text(run)):
                anchor_run = run
                break

    if anchor_run:
        start_elem = anchor_run
        end_elem = anchor_run
    else:
        # Anchor spans multiple runs or not found — attach to whole
        # paragraph.  Use the first and last child elements so that
        # markers stay *inside* the w:p (a bare w:r in w:body is
        # invalid OOXML and causes Word to reject the file).
        children = [
            c for c in para.childNodes
            if c.nodeType == c.ELEMENT_NODE
        ]
        if children:
            start_elem = children[0]
            end_elem = children[-1]
        else:
            start_elem = para
            end_elem = para

    try:
        comment_writer.add_comment(
            comment_id=next_id(),
            text=comment_text,
            dom=dom,
            start_elem=start_elem,
            end_elem=end_elem,
        )
    except Exception as e:
        return {
            "edit_index": edit_index,
            "status": "error",
            "message": f"Failed to add comment: {e}",
        }

    return {"edit_index": edit_index, "status": "ok"}


# ---------------------------------------------------------------------------
# Hyperlinks
# ---------------------------------------------------------------------------

HYPERLINK_REL_TYPE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/"
    "relationships/hyperlink"
)


def make_rel_id_generator(rels_dom):
    """Return a callable yielding fresh rId strings unused in rels_dom."""
    max_n = 0
    for rel in rels_dom.getElementsByTagName("Relationship"):
        rid = rel.getAttribute("Id")
        if rid.startswith("rId"):
            try:
                max_n = max(max_n, int(rid[3:]))
            except ValueError:
                pass
    state = {"n": max_n}

    def next_rid():
        state["n"] += 1
        return f"rId{state['n']}"

    return next_rid


def add_hyperlink_relationship(rels_dom, rel_id, url):
    """Append an external hyperlink Relationship to the rels DOM."""
    root = rels_dom.documentElement
    elem = rels_dom.createElementNS(root.namespaceURI, "Relationship")
    elem.setAttribute("Id", rel_id)
    elem.setAttribute("Type", HYPERLINK_REL_TYPE)
    elem.setAttribute("Target", url)        # minidom escapes on serialize
    elem.setAttribute("TargetMode", "External")
    root.appendChild(elem)


def _rpr_with_hyperlink_style(run):
    """rPr string for a linked run: existing formatting plus the Hyperlink
    character style (rStyle must come first in CT_RPr)."""
    inner = ""
    rPr_nodes = run.getElementsByTagName("w:rPr")
    if rPr_nodes:
        inner = "".join(
            child.toxml()
            for child in rPr_nodes[0].childNodes
            if child.nodeType == child.ELEMENT_NODE
            and child.tagName != "w:rStyle"
        )
    return f'<w:rPr><w:rStyle w:val="Hyperlink"/>{inner}</w:rPr>'


def apply_hyperlink(dom, edit, edit_index, rel_id_gen, rels_dom):
    """Wrap anchor text in a clickable external hyperlink (not tracked).

    Only plain runs that are direct children of the paragraph are linked;
    text already inside a hyperlink or a tracked change is left untouched.
    """
    url = edit.get("url")
    anchor = edit.get("anchor") or edit.get("display")
    para_num = edit.get("para")

    if not url or not anchor:
        return {"edit_index": edit_index, "status": "error",
                "message": "hyperlink edit requires 'url' and 'anchor'"}

    para, _note, problem = resolve_paragraph(dom, anchor, para_num)
    if para is None and para_num and not problem:
        para = find_paragraph_by_number(dom, para_num)
    if para is None:
        return {"edit_index": edit_index, "status": "error",
                "message": problem or
                f"Could not find paragraph for anchor: {anchor[:80]}..."}

    # Direct-child runs only — avoid nesting in existing hyperlinks/tracked changes.
    text_map = []
    offset = 0
    for child in para.childNodes:
        if child.nodeType == child.ELEMENT_NODE and child.tagName == "w:r":
            rt = get_run_text(child)
            if rt:
                text_map.append((child, rt, offset, offset + len(rt)))
                offset += len(rt)

    full_text = "".join(item[1] for item in text_map)
    match_start = full_text.find(anchor)
    if match_start != -1:
        match_end = match_start + len(anchor)
    else:
        norm_full = _normalize_for_search(full_text)
        norm_anchor = _normalize_for_search(anchor)
        match_start = norm_full.find(norm_anchor)
        if match_start == -1:
            return {"edit_index": edit_index, "status": "skipped",
                    "message": (f"Anchor not found in plain runs (may already be "
                                f"linked or inside a tracked change): {anchor[:80]}...")}
        match_end = match_start + len(norm_anchor)

    affected = []
    for run, rt, r_start, r_end in text_map:
        if r_end <= match_start or r_start >= match_end:
            continue
        affected.append((run, rt, max(0, match_start - r_start),
                         min(len(rt), match_end - r_start)))

    if not affected:
        return {"edit_index": edit_index, "status": "skipped",
                "message": f"No plain runs overlap anchor: {anchor[:80]}..."}

    rel_id = rel_id_gen()
    add_hyperlink_relationship(rels_dom, rel_id, url)

    for run, rt, portion_start, portion_end in affected:
        before_text = rt[:portion_start]
        matched_text = rt[portion_start:portion_end]
        after_text = rt[portion_end:]
        rPr_nodes = run.getElementsByTagName("w:rPr")
        rPr_xml = rPr_nodes[0].toxml() if rPr_nodes else ""

        if before_text:
            sp = ' xml:space="preserve"' if before_text != before_text.strip() else ""
            dom_insert_before(
                dom, run,
                f'<w:r>{rPr_xml}<w:t{sp}>{_escape_xml(before_text)}</w:t></w:r>')

        sp_m = ' xml:space="preserve"' if matched_text != matched_text.strip() else ""
        dom_insert_before(
            dom, run,
            f'<w:hyperlink r:id="{rel_id}">'
            f'<w:r>{_rpr_with_hyperlink_style(run)}'
            f'<w:t{sp_m}>{_escape_xml(matched_text)}</w:t></w:r></w:hyperlink>')

        if after_text:
            sp = ' xml:space="preserve"' if after_text != after_text.strip() else ""
            dom_insert_before(
                dom, run,
                f'<w:r>{rPr_xml}<w:t{sp}>{_escape_xml(after_text)}</w:t></w:r>')

        run.parentNode.removeChild(run)

    return {"edit_index": edit_index, "status": "ok"}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _die(message):
    """Print error JSON and exit."""
    print(json.dumps({"status": "error", "message": message}))
    sys.exit(2)


def main():
    if sys.argv[1:2] == ["--count-nbsp"]:
        count_nbsp_main(sys.argv[2:])
        return

    parser = argparse.ArgumentParser(
        description="Apply batch edits to a .docx file as tracked changes"
    )
    parser.add_argument(
        "--input", required=True,
        help="Path to original .docx file",
    )
    parser.add_argument(
        "--edits", required=True, nargs="+", action="extend",
        help="Path to one or more edits JSON files, applied in order",
    )
    parser.add_argument(
        "--author", default="Claude",
        help="Author name for tracked changes",
    )
    parser.add_argument(
        "--output", required=True,
        help="Output .docx path",
    )
    parser.add_argument(
        "--normalize-nbsp", action="store_true",
        help=(
            "Replace the ordinary space after each ¶/§ with a nonbreaking "
            "space (U+00A0). Applied WITHOUT tracked changes — no change "
            "bars. Off by default; disclose in the analysis document when "
            "used. Count is reported as nbsp_normalized."
        ),
    )
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.is_file():
        _die(f"Input file not found: {args.input}")

    edits = []
    origins = []   # (file name, index within that file) per edit
    for name in args.edits:
        edits_path = Path(name)
        if not edits_path.is_file():
            _die(f"Edits file not found: {name}")
        try:
            batch = json.loads(edits_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            _die(f"Invalid JSON in edits file {name}: {e}")
        if not isinstance(batch, list):
            _die(f"Edits must be a JSON array: {name}")
        for j, edit in enumerate(batch):
            if not isinstance(edit, dict):
                _die(f"Edit {j} in {name} is not a JSON object")
            edits.append(edit)
            origins.append((edits_path.name, j))

    # ------------------------------------------------------------------
    # Read all ZIP entries into memory
    # ------------------------------------------------------------------
    try:
        with zipfile.ZipFile(input_path, 'r') as zf:
            zip_entries = {name: zf.read(name) for name in zf.namelist()}
    except zipfile.BadZipFile as e:
        _die(f"Not a valid .docx file: {e}")

    if "word/document.xml" not in zip_entries:
        _die("word/document.xml not found in input file")

    # ------------------------------------------------------------------
    # Parse DOMs for files we may modify
    # ------------------------------------------------------------------
    doc_dom = defusedxml.minidom.parseString(
        zip_entries["word/document.xml"]
    )

    rels_key = "word/_rels/document.xml.rels"
    if rels_key in zip_entries:
        rels_dom = defusedxml.minidom.parseString(zip_entries[rels_key])
    else:
        rels_dom = defusedxml.minidom.parseString(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns='
            '"http://schemas.openxmlformats.org/package/2006/relationships"/>'
        )

    ct_key = "[Content_Types].xml"
    ct_dom = defusedxml.minidom.parseString(zip_entries[ct_key])

    para_map = set_paragraph_map(doc_dom, zip_entries)

    next_id = make_id_generator(doc_dom)
    rel_id_gen = make_rel_id_generator(rels_dom)
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------
    # Set up people.xml and comment writer
    # ------------------------------------------------------------------
    people_dom, people_modified = ensure_people_xml(
        zip_entries.get("word/people.xml"), args.author
    )
    comment_writer = CommentWriter(
        zip_entries, rels_dom, ct_dom, args.author, timestamp, rel_id_gen
    )

    # ------------------------------------------------------------------
    # Apply edits
    # ------------------------------------------------------------------
    results = []
    errors = []
    hyperlinks_added = False

    for i, edit in enumerate(edits):
        edit_type = edit.get("type", "replace")
        edit = _strip_extraction_markers(doc_dom, edit)

        # Where the edit will land, worked out before it changes anything.
        target = edit.get("old") if edit_type == "replace" else (
            edit.get("anchor") or edit.get("display"))
        placed, note = None, None
        if isinstance(target, str) and target:
            placed, note, _problem = resolve_paragraph(
                doc_dom, target, edit.get("para"))

        if edit_type == "replace":
            result = apply_replace(
                doc_dom, edit, i, args.author, timestamp, next_id,
                comment_writer,
            )
        elif edit_type == "comment":
            result = apply_comment(doc_dom, edit, i, next_id, comment_writer)
        elif edit_type == "hyperlink":
            result = apply_hyperlink(doc_dom, edit, i, rel_id_gen, rels_dom)
            if result["status"] == "ok":
                hyperlinks_added = True
        else:
            result = {
                "edit_index": i,
                "status": "error",
                "message": f"Unknown edit type: {edit_type}",
            }

        if note and result["status"] != "error":
            result["message"] = "; ".join(
                m for m in (result.get("message"), note) if m)
            result["para_found"] = para_map.number_of(placed)
        if len(args.edits) > 1:
            result["source"], result["source_index"] = origins[i]

        results.append(result)
        if result["status"] == "error":
            errors.append(result)

    # ------------------------------------------------------------------
    # Typographic normalization (untracked) — runs after the edits so newly
    # inserted text is normalized too
    # ------------------------------------------------------------------
    nbsp_normalized, nbsp_skipped_record_cites = (
        normalize_nbsp(doc_dom) if args.normalize_nbsp else (0, 0))

    # ------------------------------------------------------------------
    # Build output ZIP
    # ------------------------------------------------------------------
    # Always-modified entries
    modified = {
        "word/document.xml": serialize_dom_utf8(doc_dom),
    }

    # People.xml (may be new or updated)
    if people_modified:
        people_bytes = serialize_dom_utf8(people_dom)
        if "word/people.xml" in zip_entries:
            modified["word/people.xml"] = people_bytes
        # else: handled as 'added' below

    # Comment entries (ct + comment parts are modified in place by CommentWriter)
    added = {}
    if comment_writer._dirty:
        modified[ct_key] = serialize_dom_utf8(ct_dom)
        for name, data in comment_writer.get_entries().items():
            if name in zip_entries:
                modified[name] = data
            else:
                added[name] = data

    # rels is modified in place by comments and/or hyperlinks
    if comment_writer._dirty or hyperlinks_added:
        modified[rels_key] = serialize_dom_utf8(rels_dom)

    # People.xml as new entry if it didn't exist
    if people_modified and "word/people.xml" not in zip_entries:
        added["word/people.xml"] = serialize_dom_utf8(people_dom)

    build_output_zip(input_path, args.output, modified, added)

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    summary = {
        "status": "error" if errors else "ok",
        "edits_total": len(edits),
        "edits_applied": sum(
            1 for r in results if r["status"] == "ok"
        ),
        "edits_partial": sum(
            1 for r in results if r["status"] == "partial"
        ),
        "edits_skipped": sum(
            1 for r in results if r["status"] == "skipped"
        ),
        "edits_failed": sum(
            1 for r in results if r["status"] == "error"
        ),
        "nbsp_normalized": nbsp_normalized,
        "nbsp_skipped_record_cites": nbsp_skipped_record_cites,
        "edit_results": results,
    }

    print(json.dumps(summary, indent=2))
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
