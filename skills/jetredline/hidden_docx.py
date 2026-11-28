#!/usr/bin/env python3
"""Concealed text in a .docx: text a machine reads that the page does not show.

The PDF half of this check is ``hidden_text.py`` (vendored from jetbriefcheck),
which renders each span and measures ink. A .docx has no rendered page to
measure, so this half reads the formatting that decides whether a run prints:

    hidden_formatting   w:vanish / w:specVanish / w:webHidden ("Hidden" in
                        Word's Font dialog). The run exists and does not print.
    background_color    Text coloured to match what it sits on: white on the
                        page, or any colour on shading or highlight of nearly
                        the same colour (WCAG contrast below 1.5).
    sub_legible         Type of 2 points or smaller.
    invisible_characters
                        Runs of zero-width, bidi-control, variation-selector or
                        Unicode tag-block characters in otherwise visible text.

Each property is resolved the way Word resolves it: the run's own setting,
then its character style, then the paragraph's style, each down its basedOn
chain, then the document defaults.

**Findings are formatting that conceals, and nothing else.** A draft also
carries text that is off the page for ordinary reasons: tracked deletions,
comments, field codes, document variables, custom XML, document properties.
Those are counted in an inventory, so the reader knows they exist, and are
raised only when one of them holds a run of invisible characters. Reporting
every comment and tracked deletion would put a finding on nearly every
chambers draft, and a banner that is always up is a banner nobody reads.

The same thresholds as the PDF scan decide what is worth reporting: a
concealed run must reach 8 characters, 5 of them letters or digits, after
adjacent runs in the paragraph are merged. ``concealed_run_nodes`` does not
apply that floor: extract_text.py uses it to leave *every* concealed run out
of the text the passes read, because text that does not print is not part of
the draft a reader sees, whatever its length.

Usage (normally through hidden_scan.py):
    hidden_docx.py draft.docx            # summary without the concealed text
    hidden_docx.py draft.docx --json     # full record, concealed text included
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zipfile
from pathlib import Path

import defusedxml.minidom

import hidden_text as H

DETECTOR_HIDDEN_FORMATTING = "hidden_formatting"
DETECTOR_BACKGROUND_COLOR = "background_color"
DETECTOR_SUB_LEGIBLE = "sub_legible"
DETECTOR_INVISIBLE_CHARS = "invisible_characters"

DETECTOR_LABELS = {
    DETECTOR_HIDDEN_FORMATTING: "Text formatted as hidden",
    DETECTOR_BACKGROUND_COLOR: "Text coloured to match its background",
    DETECTOR_SUB_LEGIBLE: "Text too small to read",
    DETECTOR_INVISIBLE_CHARS: "Invisible characters embedded in the text",
}

# w:sz is in half-points; 4 is 2pt.
MAX_ILLEGIBLE_HALF_POINTS = 4
# A run of invisible characters shorter than this is noise (a stray zero-width
# space from a web paste), as in the PDF scan.
MIN_INVISIBLE_RUN = 4

_TOGGLES = ("vanish", "specVanish", "webHidden")

# Word's named highlight colours.
_HIGHLIGHT = {
    "black": "000000", "blue": "0000FF", "cyan": "00FFFF", "green": "00FF00",
    "magenta": "FF00FF", "red": "FF0000", "yellow": "FFFF00",
    "white": "FFFFFF", "darkBlue": "000080", "darkCyan": "008080",
    "darkGreen": "008000", "darkMagenta": "800080", "darkRed": "800000",
    "darkYellow": "808000", "darkGray": "808080", "lightGray": "C0C0C0",
}

_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}$")


# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------

def _child(elem, tag: str):
    """First direct child element named ``tag``, or None (direct children
    only: w:rPrChange / w:pPrChange hold a run's *previous* properties)."""
    if elem is None:
        return None
    for c in elem.childNodes:
        if c.nodeType == c.ELEMENT_NODE and c.nodeName == tag:
            return c
    return None


def _val(elem, tag: str):
    c = _child(elem, tag)
    return c.getAttribute("w:val") if c is not None else None


def _on(elem) -> bool:
    """A toggle element's value: present means on unless w:val says off."""
    return elem.getAttribute("w:val") not in ("0", "false", "off")


def _rgb(hexcode: str | None):
    if not hexcode or not _HEX_RE.match(hexcode):
        return None
    return tuple(int(hexcode[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _own_props(rpr) -> dict:
    """The properties one w:rPr sets itself."""
    props: dict = {}
    if rpr is None:
        return props
    for name in _TOGGLES:
        el = _child(rpr, f"w:{name}")
        if el is not None:
            props[name] = _on(el)
    color = _val(rpr, "w:color")
    if color:
        props["color"] = color
    sz = _val(rpr, "w:sz")
    if sz and sz.isdigit():
        props["sz"] = int(sz)
    shd = _child(rpr, "w:shd")
    if shd is not None and shd.getAttribute("w:fill"):
        props["fill"] = shd.getAttribute("w:fill")
    hl = _val(rpr, "w:highlight")
    if hl:
        props["highlight"] = hl
    return props


def _para_fill(ppr):
    shd = _child(ppr, "w:shd")
    return shd.getAttribute("w:fill") if shd is not None else None


class _Styles:
    """Run and paragraph-shading properties of each style, chain-resolved."""

    def __init__(self, xml_bytes: bytes | None):
        self._styles: dict[str, dict] = {}
        self.default_para: str | None = None
        self.defaults: dict = {}
        self._cache: dict[str, dict] = {}
        if not xml_bytes:
            return
        dom = defusedxml.minidom.parseString(xml_bytes)
        for dflt in dom.getElementsByTagName("w:rPrDefault"):
            self.defaults = _own_props(_child(dflt, "w:rPr"))
            break
        for style in dom.getElementsByTagName("w:style"):
            sid = style.getAttribute("w:styleId")
            self._styles[sid] = {
                "basedOn": _val(style, "w:basedOn"),
                "props": _own_props(_child(style, "w:rPr")),
                "para_fill": _para_fill(_child(style, "w:pPr")),
            }
            if (style.getAttribute("w:type") == "paragraph"
                    and style.getAttribute("w:default") in ("1", "true", "on")):
                self.default_para = sid

    def resolved(self, style_id: str | None) -> dict:
        """Properties a style contributes, nearest setting winning down the
        basedOn chain. ``para_fill`` rides along under that key."""
        if not style_id or style_id not in self._styles:
            return {}
        if style_id in self._cache:
            return self._cache[style_id]
        out: dict = {}
        seen = set()
        sid = style_id
        while sid and sid in self._styles and sid not in seen:
            seen.add(sid)
            entry = self._styles[sid]
            for k, v in entry["props"].items():
                out.setdefault(k, v)
            if entry["para_fill"]:
                out.setdefault("para_fill", entry["para_fill"])
            sid = entry["basedOn"]
        self._cache[style_id] = out
        return out


# ---------------------------------------------------------------------------
# Run classification
# ---------------------------------------------------------------------------

def _ancestor(node, local: str, stop=None):
    n = node.parentNode
    while n is not None and n is not stop and n.nodeType == n.ELEMENT_NODE:
        if (n.localName or "") == local:
            return n
        n = n.parentNode
    return None


def _run_text(run) -> str:
    """Visible-candidate text of a run: w:t only (w:delText is a tracked
    deletion, inventoried separately)."""
    parts = []
    for t in run.getElementsByTagName("w:t"):
        parts.append("".join(c.data for c in t.childNodes
                             if c.nodeType in (c.TEXT_NODE, c.CDATA_SECTION_NODE)))
    return "".join(parts)


def _effective(run, para, styles: _Styles) -> dict:
    """Effective run properties plus ``background`` (hex or None)."""
    rpr = _child(run, "w:rPr")
    ppr = _child(para, "w:pPr") if para is not None else None
    props = dict(_own_props(rpr))
    char_style = styles.resolved(_val(rpr, "w:rStyle"))
    para_style_id = _val(ppr, "w:pStyle") if ppr is not None else None
    para_style = styles.resolved(para_style_id or styles.default_para)
    for layer in (char_style, para_style, styles.defaults):
        for k, v in layer.items():
            if k != "para_fill":
                props.setdefault(k, v)

    background = None
    fill = props.get("fill")
    if fill and fill != "auto":
        background = fill
    elif props.get("highlight") in _HIGHLIGHT:
        background = _HIGHLIGHT[props["highlight"]]
    else:
        para_fill = (_para_fill(ppr) if ppr is not None else None) \
            or para_style.get("para_fill")
        if para_fill and para_fill != "auto":
            background = para_fill
        else:
            cell = _ancestor(run, "tc")
            if cell is not None:
                cell_fill = _para_fill(_child(cell, "w:tcPr"))
                if cell_fill and cell_fill != "auto":
                    background = cell_fill
    props["background"] = background
    return props


def _classify(props: dict, page_background: str) -> tuple[str, str] | None:
    """(detector, explanation) when a run with these properties does not
    show on the page, else None."""
    for name in _TOGGLES:
        if props.get(name):
            what = {"vanish": "hidden-text formatting (w:vanish)",
                    "specVanish": "hidden-text formatting (w:specVanish)",
                    "webHidden": "hidden in web layout (w:webHidden)"}[name]
            return DETECTOR_HIDDEN_FORMATTING, what
    sz = props.get("sz")
    if sz is not None and 0 < sz <= MAX_ILLEGIBLE_HALF_POINTS:
        return DETECTOR_SUB_LEGIBLE, f"set in {sz / 2:g}pt type"
    color = props.get("color")
    fg = _rgb(color)
    if fg is not None:  # "auto" picks a readable colour and is never concealed
        bg_hex = props.get("background") or page_background
        bg = _rgb(bg_hex) or (1.0, 1.0, 1.0)
        ratio = H.contrast_ratio(fg, bg)
        if ratio < H.MIN_CONTRAST_RATIO:
            return (DETECTOR_BACKGROUND_COLOR,
                    f"text colour #{color.upper()} on background "
                    f"#{(bg_hex or 'FFFFFF').upper()} "
                    f"(contrast {ratio:.2f}; 1.00 is identical)")
    return None


def _page_background(dom) -> str:
    for bg in dom.getElementsByTagName("w:background"):
        color = bg.getAttribute("w:color")
        if _HEX_RE.match(color or ""):
            return color
    return "FFFFFF"


def _in_deletion(run) -> bool:
    return _ancestor(run, "del") is not None or _ancestor(run, "moveFrom") is not None


def concealed_run_nodes(dom, styles_xml: bytes | None) -> dict:
    """Every run in ``dom`` that does not show on the page.

    Returns ``{run_node: (detector, explanation)}``, with no length floor.
    Tracked deletions are not included: they are removed from the as-accepted
    text by other means and are inventoried, not found.
    """
    styles = styles_xml if isinstance(styles_xml, _Styles) else _Styles(styles_xml)
    page_bg = _page_background(dom)
    out = {}
    for run in dom.getElementsByTagName("w:r"):
        if _in_deletion(run):
            continue
        para = _ancestor(run, "p")
        verdict = _classify(_effective(run, para, styles), page_bg)
        if verdict:
            out[run] = verdict
    return out


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

def _visible_context(para, concealed: dict, limit: int = 70) -> str:
    """The start of the paragraph's visible text, to help a person find it."""
    parts = []
    for run in para.getElementsByTagName("w:r"):
        if run in concealed or _in_deletion(run):
            continue
        parts.append(_run_text(run))
    text = " ".join("".join(parts).split())
    text = H.strip_invisible_characters(text)
    return text[:limit] + ("…" if len(text) > limit else "")


def _part_findings(dom, styles: _Styles, part: str) -> list[dict]:
    concealed = concealed_run_nodes(dom, styles)
    findings: list[dict] = []
    paras = [p for p in dom.getElementsByTagName("w:p")]
    for index, para in enumerate(paras, 1):
        # Merge adjacent concealed runs of one kind: a payload split across
        # many short runs must still reach the length floor as one passage.
        merged: list[dict] = []
        visible_parts: list[str] = []
        for run in para.getElementsByTagName("w:r"):
            if _ancestor(run, "p") is not para or _in_deletion(run):
                continue
            text = _run_text(run)
            if run in concealed:
                detector, why = concealed[run]
                if merged and merged[-1]["detector"] == detector \
                        and merged[-1]["open"]:
                    merged[-1]["text"] += text
                else:
                    merged.append({"detector": detector, "explanation": why,
                                   "text": text, "open": True})
            else:
                if text.strip():
                    for m in merged:
                        m["open"] = False
                visible_parts.append(text)
        context = None
        for m in merged:
            if not H._is_substantial(m["text"]):
                continue
            if context is None:
                context = _visible_context(para, concealed)
            findings.append({
                "detector": m["detector"], "part": part, "paragraph": index,
                "text": m["text"], "explanation": m["explanation"],
                "context": context,
            })
        # Invisible characters inside the paragraph's visible text.
        for label, count, decoded in H.find_invisible_characters(
                "".join(visible_parts)):
            if count < MIN_INVISIBLE_RUN:
                continue
            if context is None:
                context = _visible_context(para, concealed)
            findings.append({
                "detector": DETECTOR_INVISIBLE_CHARS, "part": part,
                "paragraph": index,
                "text": f"{count} invisible characters ({label})",
                "explanation": ("characters that carry text but render as "
                                "nothing; the Unicode tag block is the channel "
                                "used to smuggle ASCII past a human reader"),
                "decoded": decoded, "context": context,
            })
    return findings


_BODY_PARTS = re.compile(
    r"^word/(document|footnotes|endnotes|header\d*|footer\d*)\.xml$")


def _text_of(xml_bytes: bytes, tags: tuple[str, ...]) -> str:
    dom = defusedxml.minidom.parseString(xml_bytes)
    parts = []
    for tag in tags:
        for el in dom.getElementsByTagName(tag):
            parts.append("".join(c.data for c in el.childNodes
                                 if c.nodeType in (c.TEXT_NODE,
                                                   c.CDATA_SECTION_NODE)))
    return " ".join(parts)


def _all_text(xml_bytes: bytes) -> str:
    """Every text node and attribute value in a part (for containers whose
    schema we do not model: custom XML, properties)."""
    dom = defusedxml.minidom.parseString(xml_bytes)
    parts: list[str] = []

    def walk(node):
        for c in node.childNodes:
            if c.nodeType in (c.TEXT_NODE, c.CDATA_SECTION_NODE):
                parts.append(c.data)
            elif c.nodeType == c.ELEMENT_NODE:
                if c.attributes:
                    for i in range(c.attributes.length):
                        parts.append(c.attributes.item(i).value)
                walk(c)
    walk(dom)
    return " ".join(parts)


def scan_docx(path: str | Path) -> dict:
    """Scan a .docx. Returns a record with ``findings`` (concealed text
    included) and ``inventory`` (off-page containers, counted)."""
    path = Path(path)
    record: dict = {"file": str(path), "kind": "docx", "scanned": False,
                    "findings": [], "inventory": {}, "coverage_line": ""}
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            blobs = {n: zf.read(n) for n in names
                     if n.endswith(".xml") and (
                         n.startswith("word/") or n.startswith("docProps/")
                         or n.startswith("customXml/"))}
    except (zipfile.BadZipFile, OSError, KeyError) as exc:
        record["unavailable_reason"] = f"the .docx could not be opened: {exc}"
        record["coverage_line"] = (
            "The document was not scanned for concealed text. Whether it "
            "contains text invisible to a reader is unknown, not ruled out.")
        return record
    if "word/document.xml" not in blobs:
        record["unavailable_reason"] = "no word/document.xml; not a .docx"
        record["coverage_line"] = (
            "The document was not scanned for concealed text. Whether it "
            "contains text invisible to a reader is unknown, not ruled out.")
        return record

    styles = _Styles(blobs.get("word/styles.xml"))
    findings: list[dict] = []
    runs_scanned = 0
    deletions = deleted_chars = field_chars = 0
    container_text: dict[str, list[str]] = {}

    for name in sorted(blobs):
        if not _BODY_PARTS.match(name):
            continue
        dom = defusedxml.minidom.parseString(blobs[name])
        part = name[len("word/"):-len(".xml")]
        findings.extend(_part_findings(dom, styles, part))
        runs_scanned += len(dom.getElementsByTagName("w:r"))
        dels = dom.getElementsByTagName("w:del")
        deletions += len(dels)
        del_text = _text_of(blobs[name], ("w:delText",))
        deleted_chars += len(del_text)
        container_text.setdefault("tracked deletions", []).append(del_text)
        instr = _text_of(blobs[name], ("w:instrText", "w:delInstrText"))
        for fld in dom.getElementsByTagName("w:fldSimple"):
            instr += " " + fld.getAttribute("w:instr")
        field_chars += len(instr.strip())
        container_text.setdefault("field codes", []).append(instr)

    comments = 0
    if "word/comments.xml" in blobs:
        cdom = defusedxml.minidom.parseString(blobs["word/comments.xml"])
        comments = len(cdom.getElementsByTagName("w:comment"))
        container_text["comments"] = [_text_of(blobs["word/comments.xml"],
                                               ("w:t",))]
    doc_vars = 0
    if "word/settings.xml" in blobs:
        sdom = defusedxml.minidom.parseString(blobs["word/settings.xml"])
        dv = sdom.getElementsByTagName("w:docVar")
        doc_vars = len(dv)
        container_text["document variables"] = [
            " ".join(v.getAttribute("w:name") + " " + v.getAttribute("w:val")
                     for v in dv)]
    custom_parts = [n for n in blobs if re.match(r"^customXml/item\d+\.xml$", n)]
    container_text["custom XML"] = [_all_text(blobs[n]) for n in custom_parts]
    custom_props = 0
    for n in ("docProps/core.xml", "docProps/app.xml", "docProps/custom.xml"):
        if n in blobs:
            container_text.setdefault("document properties", []).append(
                _all_text(blobs[n]))
    if "docProps/custom.xml" in blobs:
        pdom = defusedxml.minidom.parseString(blobs["docProps/custom.xml"])
        custom_props = len(pdom.getElementsByTagName("property"))

    # A container is raised only when it holds invisible characters.
    for label, chunks in container_text.items():
        for run_label, count, decoded in H.find_invisible_characters(
                "\n".join(chunks)):
            if count < MIN_INVISIBLE_RUN:
                continue
            findings.append({
                "detector": DETECTOR_INVISIBLE_CHARS, "part": label,
                "paragraph": None,
                "text": f"{count} invisible characters ({run_label})",
                "explanation": f"invisible characters inside the {label}",
                "decoded": decoded, "context": "",
            })

    record.update(
        scanned=True,
        findings=findings,
        runs_scanned=runs_scanned,
        inventory={
            "tracked_deletions": deletions,
            "tracked_deletion_chars": deleted_chars,
            "comments": comments,
            "field_code_chars": field_chars,
            "document_variables": doc_vars,
            "custom_xml_parts": len(custom_parts),
            "custom_properties": custom_props,
        },
    )
    record["coverage_line"] = _coverage_line(record)
    return record


def _coverage_line(record: dict) -> str:
    inv = record["inventory"]
    n = len(record["findings"])
    parts = [f"{record['runs_scanned']} text run(s) in the body, footnotes, "
             f"headers and footers were checked against their formatting"]
    parts.append(f"{n} concealed passage(s) found" if n
                 else "no concealed text was found")
    off_page = []
    if inv["tracked_deletions"]:
        off_page.append(f"{inv['tracked_deletions']} tracked deletion(s)")
    if inv["comments"]:
        off_page.append(f"{inv['comments']} comment(s)")
    if inv["field_code_chars"]:
        off_page.append(f"{inv['field_code_chars']} characters of field codes")
    if inv["document_variables"]:
        off_page.append(f"{inv['document_variables']} document variable(s)")
    if inv["custom_xml_parts"]:
        off_page.append(f"{inv['custom_xml_parts']} custom XML part(s)")
    if inv["custom_properties"]:
        off_page.append(f"{inv['custom_properties']} custom propert"
                        f"{'y' if inv['custom_properties'] == 1 else 'ies'}")
    if off_page:
        parts.append("the file also carries, off the printed page as a matter "
                     "of course, " + ", ".join(off_page)
                     + " (counted, and examined only for invisible characters)")
    return ("; ".join(parts) + ". Detection covers hidden-text formatting, "
            "text coloured to match its background, type of 2pt or smaller, "
            "and invisible Unicode characters. It does not cover text inside "
            "images or embedded objects.")


def summarize(finding: dict) -> dict:
    """A finding without its concealed text, for anything a model reads."""
    import hashlib
    text = finding.get("text", "")
    return {
        "detector": finding["detector"],
        "part": finding.get("part"),
        "paragraph": finding.get("paragraph"),
        "char_count": len(text),
        "sha256_12": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
        "explanation": finding.get("explanation", ""),
        "context": finding.get("context", ""),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scan a .docx for concealed text")
    parser.add_argument("docx")
    parser.add_argument("--json", action="store_true",
                        help="full record, concealed text INCLUDED")
    args = parser.parse_args()
    record = scan_docx(args.docx)
    if args.json:
        print(json.dumps(record, indent=2, ensure_ascii=False))
    else:
        print(record["coverage_line"])
        for f in record["findings"]:
            s = summarize(f)
            where = (f"{s['part']}, paragraph {s['paragraph']}"
                     if s["paragraph"] else s["part"])
            print(f"  {DETECTOR_LABELS.get(s['detector'], s['detector'])}: "
                  f"{where}; {s['char_count']} characters; {s['explanation']}")
    return 0 if record["scanned"] else 2


if __name__ == "__main__":
    sys.exit(main())
