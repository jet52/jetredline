"""Tests for extract_text.py — .docx -> markdown extraction."""

import zipfile

import pytest

from extract_text import extract

_DOC_HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
    '<w:body>'
)
_DOC_FOOTER = '</w:body></w:document>'

_NUMBERING_PILCROW = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:numbering'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:abstractNum w:abstractNumId="0">'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
    '<w:lvlText w:val="[¶%1]"/></w:lvl>'
    '</w:abstractNum>'
    '<w:num w:numId="5"><w:abstractNumId w:val="0"/></w:num>'
    '</w:numbering>'
)

_FOOTNOTES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:footnotes'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
    '<w:footnote w:id="2"><w:p><w:r><w:t>See 2024 ND 156, ¶ 12.</w:t></w:r></w:p></w:footnote>'
    '</w:footnotes>'
)


def _p(text):
    return f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _numbered_p(text, num_id="5", ilvl="0"):
    return (f'<w:p><w:pPr><w:numPr><w:ilvl w:val="{ilvl}"/>'
            f'<w:numId w:val="{num_id}"/></w:numPr></w:pPr>'
            f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>')


def make_docx(tmp_path, body_xml, numbering=None, footnotes=None,
              name="draft.docx"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", _DOC_HEADER + body_xml + _DOC_FOOTER)
        if numbering:
            zf.writestr("word/numbering.xml", numbering)
        if footnotes:
            zf.writestr("word/footnotes.xml", footnotes)
    return path


def test_basic_paragraphs(tmp_path):
    docx = make_docx(tmp_path, _p("First paragraph.") + _p("Second paragraph."))
    text, summary = extract(docx)
    assert text == "First paragraph.\n\nSecond paragraph.\n"
    assert summary["paragraphs"] == 2


def test_literal_para_markers_pass_through(tmp_path):
    body = "".join(_p(f"[¶{n}] Text of paragraph {n}.") for n in range(1, 5))
    docx = make_docx(tmp_path, body, numbering=_NUMBERING_PILCROW)
    text, summary = extract(docx)
    assert "[¶2] Text of paragraph 2." in text
    assert summary["literal_para_markers"] == 4
    assert summary["synthesized_numbering"] == 0


def test_auto_numbering_synthesized(tmp_path):
    body = "".join(_numbered_p(f"Text of paragraph {n}.") for n in range(1, 4))
    docx = make_docx(tmp_path, body, numbering=_NUMBERING_PILCROW)
    text, summary = extract(docx)
    assert "[¶1] Text of paragraph 1." in text
    assert "[¶3] Text of paragraph 3." in text
    assert summary["synthesized_numbering"] == 3


def test_start_override_respected(tmp_path):
    numbering = _NUMBERING_PILCROW.replace(
        '<w:num w:numId="5"><w:abstractNumId w:val="0"/></w:num>',
        '<w:num w:numId="5"><w:abstractNumId w:val="0"/>'
        '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="7"/></w:lvlOverride>'
        '</w:num>')
    body = _numbered_p("First.") + _numbered_p("Second.")
    docx = make_docx(tmp_path, body, numbering=numbering)
    text, _ = extract(docx)
    assert "[¶7] First." in text
    assert "[¶8] Second." in text


def test_tracked_changes_as_accepted(tmp_path):
    body = (
        '<w:p><w:r><w:t xml:space="preserve">The court </w:t></w:r>'
        '<w:del w:id="1" w:author="Claude">'
        '<w:r><w:delText xml:space="preserve">finds </w:delText></w:r></w:del>'
        '<w:ins w:id="2" w:author="Claude">'
        '<w:r><w:t xml:space="preserve">concludes </w:t></w:r></w:ins>'
        '<w:r><w:t>otherwise.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    text, summary = extract(docx)
    assert text == "The court concludes otherwise.\n"
    assert summary["tracked_insertions"] == 1
    assert summary["tracked_deletions"] == 1


def test_footnotes_extracted(tmp_path):
    body = (
        '<w:p><w:r><w:t>A claim.</w:t></w:r>'
        '<w:r><w:footnoteReference w:id="2"/></w:r>'
        '<w:r><w:t xml:space="preserve"> More text.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body, footnotes=_FOOTNOTES)
    text, summary = extract(docx)
    assert "A claim.[^2] More text." in text
    assert "[^2]: See 2024 ND 156, ¶ 12." in text
    assert summary["footnotes"] == 1


def test_textbox_and_field_instructions_excluded(tmp_path):
    body = (
        '<w:p><w:r><w:t>Visible text.</w:t></w:r>'
        '<w:r><w:instrText xml:space="preserve"> HYPERLINK "http://x" </w:instrText></w:r>'
        '<w:r><w:pict><w:txbxContent>'
        '<w:p><w:r><w:t>Text box content.</w:t></w:r></w:p>'
        '</w:txbxContent></w:pict></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    text, summary = extract(docx)
    assert text == "Visible text.\n"
    assert summary["paragraphs"] == 1


def test_tabs_breaks_and_nbsp_preserved(tmp_path):
    body = (
        '<w:p><w:r><w:t xml:space="preserve">¶ 12 line one</w:t>'
        '<w:br/><w:t>line two</w:t><w:tab/><w:t>after tab</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    text, _ = extract(docx)
    assert "¶ 12 line one\nline two\tafter tab" in text


def test_table_paragraphs_included(tmp_path):
    body = (
        '<w:tbl><w:tr><w:tc>' + _p("Cell text.") + '</w:tc></w:tr></w:tbl>'
        + _p("Body text.")
    )
    docx = make_docx(tmp_path, body)
    text, _ = extract(docx)
    assert "Cell text." in text
    assert "Body text." in text


def test_empty_paragraphs_skipped(tmp_path):
    docx = make_docx(tmp_path, _p("One.") + "<w:p/>" + _p("Two."))
    text, summary = extract(docx)
    assert text == "One.\n\nTwo.\n"
    assert summary["paragraphs"] == 2


def test_not_a_docx_raises(tmp_path):
    path = tmp_path / "bad.docx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("unrelated.txt", "nope")
    with pytest.raises(ValueError):
        extract(path)


_STYLES_MAINBODY = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:styles'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:style w:type="paragraph" w:styleId="MainBody">'
    '<w:basedOn w:val="Normal"/>'
    '<w:pPr><w:numPr><w:numId w:val="5"/></w:numPr></w:pPr>'
    '</w:style>'
    '<w:style w:type="paragraph" w:styleId="BlockQuote">'
    '<w:basedOn w:val="MainBody"/>'
    '<w:pPr><w:numPr><w:numId w:val="0"/></w:numPr></w:pPr>'
    '</w:style>'
    '</w:styles>'
)


def _styled_p(text, style):
    return (f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr>'
            f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>')


def test_style_chain_numbering_and_numid_zero_suppression(tmp_path):
    body = (
        _styled_p("First numbered.", "MainBody")
        + _styled_p("A quoted passage.", "BlockQuote")
        + _styled_p("Second numbered.", "MainBody")
    )
    path = tmp_path / "styled.docx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", _DOC_HEADER + body + _DOC_FOOTER)
        zf.writestr("word/numbering.xml", _NUMBERING_PILCROW)
        zf.writestr("word/styles.xml", _STYLES_MAINBODY)
    text, summary = extract(path)
    lines = text.split("\n\n")
    assert lines[0] == "[¶1] First numbered."
    # numId=0 → no ¶ marker; the quote-named style → block-quote prefix
    assert lines[1] == "> A quoted passage."
    assert lines[2].rstrip() == "[¶2] Second numbered."
    assert summary["synthesized_numbering"] == 2


# ---------------------------------------------------------------------------
# Structure markers: headings ("# I") and block quotes ("> ")
# ---------------------------------------------------------------------------

_NUMBERING_OUTLINE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:numbering'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:abstractNum w:abstractNumId="0">'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
    '<w:lvlText w:val="[¶%1]"/></w:lvl>'
    '</w:abstractNum>'
    '<w:abstractNum w:abstractNumId="1">'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="upperRoman"/>'
    '<w:lvlText w:val="%1"/></w:lvl>'
    '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="upperLetter"/>'
    '<w:lvlText w:val="%2"/></w:lvl>'
    '</w:abstractNum>'
    '<w:num w:numId="5"><w:abstractNumId w:val="0"/></w:num>'
    '<w:num w:numId="1"><w:abstractNumId w:val="1"/></w:num>'
    '</w:numbering>'
)

# The shape of the ND chambers template: auto-numbered Heading1/Heading2 with
# no text of their own, a body style that carries an outline level, a
# quote-named block-quote style, and a hanging-indent signature style.
_STYLES_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:styles'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
    '<w:name w:val="Normal"/><w:pPr><w:jc w:val="both"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading1">'
    '<w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:numPr><w:numId w:val="1"/></w:numPr><w:jc w:val="center"/>'
    '<w:outlineLvl w:val="0"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading2">'
    '<w:name w:val="heading 2"/><w:basedOn w:val="Heading1"/>'
    '<w:pPr><w:numPr><w:ilvl w:val="1"/></w:numPr>'
    '<w:outlineLvl w:val="1"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="MainBody">'
    '<w:name w:val="Main Body"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:numPr><w:numId w:val="5"/></w:numPr>'
    '<w:ind w:left="0" w:firstLine="0"/><w:outlineLvl w:val="3"/></w:pPr>'
    '</w:style>'
    '<w:style w:type="paragraph" w:styleId="BlockQuote">'
    '<w:name w:val="Block Quote"/><w:basedOn w:val="MainBody"/>'
    '<w:pPr><w:numPr><w:numId w:val="0"/></w:numPr>'
    '<w:ind w:left="720" w:right="720"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="MainBodycont">'
    '<w:name w:val="Main Body cont"/><w:basedOn w:val="MainBody"/>'
    '<w:pPr><w:numPr><w:numId w:val="0"/></w:numPr></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Signature">'
    '<w:name w:val="Main Body Signature"/><w:basedOn w:val="MainBodycont"/>'
    '<w:pPr><w:ind w:left="720" w:hanging="720"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Caption">'
    '<w:name w:val="Number Block"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:ind w:left="2520" w:right="2520"/><w:jc w:val="center"/></w:pPr>'
    '</w:style>'
    '</w:styles>'
)


def _ppr_p(text, ppr):
    return (f'<w:p><w:pPr>{ppr}</w:pPr>'
            f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>')


def _template_docx(tmp_path, body, styles=_STYLES_TEMPLATE):
    path = tmp_path / "template.docx"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", _DOC_HEADER + body + _DOC_FOOTER)
        zf.writestr("word/numbering.xml", _NUMBERING_OUTLINE)
        zf.writestr("word/styles.xml", styles)
    return path


def test_auto_numbered_headings_are_marked_and_not_counted(tmp_path):
    body = (
        _styled_p("Introduction.", "MainBody")
        + _styled_p("", "Heading1")
        + _styled_p("Facts.", "MainBody")
        + _styled_p("", "Heading1")
        + _styled_p("", "Heading2")
        + _styled_p("Analysis.", "MainBody")
    )
    text, summary = extract(_template_docx(tmp_path, body))
    assert text.split("\n\n") == [
        "[¶1] Introduction.", "# I", "[¶2] Facts.", "# II", "## A",
        "[¶3] Analysis.\n",
    ]
    assert summary["headings"] == 3
    # Heading numerals are not paragraph numbers.
    assert summary["synthesized_numbering"] == 3


def test_heading_with_literal_text(tmp_path):
    styles = _STYLES_TEMPLATE.replace(
        '<w:pPr><w:numPr><w:numId w:val="1"/></w:numPr><w:jc w:val="center"/>',
        '<w:pPr><w:jc w:val="center"/>')
    body = (_styled_p("Body.", "MainBody")
            + _styled_p("STANDARD  OF REVIEW", "Heading1")
            + _styled_p("Preservation", "Heading2"))
    text, _ = extract(_template_docx(tmp_path, body, styles))
    assert "\n\n# STANDARD OF REVIEW\n\n## Preservation\n" in text


def test_outline_level_alone_is_not_a_heading(tmp_path):
    # The chambers body style carries w:outlineLvl 3; it is not a heading.
    text, summary = extract(_template_docx(
        tmp_path, _styled_p("Body text.", "MainBody")))
    assert text == "[¶1] Body text.\n"
    assert summary["headings"] == 0


def test_block_quote_by_style_is_prefixed(tmp_path):
    body = (
        _styled_p("The statute provides:", "MainBody")
        + _styled_p("First quoted paragraph.", "BlockQuote")
        + _ppr_p("Second quoted paragraph.",
                 '<w:pStyle w:val="BlockQuote"/><w:ind w:firstLine="720"/>')
        + _styled_p("N.D.C.C. § 1-02-02.", "MainBodycont")
    )
    text, summary = extract(_template_docx(tmp_path, body))
    assert text.split("\n\n") == [
        "[¶1] The statute provides:",
        "> First quoted paragraph.",
        "> Second quoted paragraph.",
        "N.D.C.C. § 1-02-02.\n",
    ]
    assert summary["block_quotes"] == 2


def test_block_quote_by_direct_indent(tmp_path):
    body = (
        _styled_p("Lead-in:", "MainBody")
        + _ppr_p("Hand-indented quotation.",
                 '<w:pStyle w:val="MainBodycont"/><w:ind w:left="720"/>')
        + _ppr_p("Barely indented, not a quote.",
                 '<w:pStyle w:val="MainBodycont"/><w:ind w:left="200"/>')
    )
    text, summary = extract(_template_docx(tmp_path, body))
    assert "\n\n> Hand-indented quotation.\n\n" in text
    assert "\n\nBarely indented, not a quote.\n" in text
    assert summary["block_quotes"] == 1


def test_block_quote_line_breaks_are_each_prefixed(tmp_path):
    body = (_styled_p("Lead-in:", "MainBody")
            + '<w:p><w:pPr><w:pStyle w:val="BlockQuote"/></w:pPr>'
              '<w:r><w:t>Line one.</w:t><w:br/><w:t>Line two.</w:t></w:r></w:p>')
    text, _ = extract(_template_docx(tmp_path, body))
    assert "> Line one.\n> Line two.\n" in text


@pytest.mark.parametrize("ppr", [
    # hanging indent: a signature block or a list item
    '<w:pStyle w:val="Signature"/>',
    '<w:pStyle w:val="MainBodycont"/><w:ind w:left="720" w:hanging="360"/>',
    # centered: a caption block
    '<w:pStyle w:val="Caption"/>',
    '<w:pStyle w:val="MainBodycont"/><w:ind w:left="720"/><w:jc w:val="center"/>',
    # numbered: an indented body paragraph or list
    '<w:pStyle w:val="MainBody"/><w:ind w:left="720"/>',
    # the previous properties of a tracked formatting change do not count
    '<w:pStyle w:val="MainBodycont"/><w:pPrChange w:id="1" w:author="x">'
    '<w:pPr><w:ind w:left="720"/></w:pPr></w:pPrChange>',
])
def test_indented_but_not_a_block_quote(tmp_path, ppr):
    body = _styled_p("Lead-in:", "MainBody") + _ppr_p("Not quoted.", ppr)
    text, summary = extract(_template_docx(tmp_path, body))
    assert "> " not in text
    assert summary["block_quotes"] == 0


def test_indent_in_a_table_is_not_a_block_quote(tmp_path):
    cell = _ppr_p("Cell text.",
                  '<w:pStyle w:val="MainBodycont"/><w:ind w:left="720"/>')
    body = (_styled_p("Lead-in:", "MainBody")
            + f'<w:tbl><w:tr><w:tc>{cell}</w:tc></w:tr></w:tbl>')
    text, _ = extract(_template_docx(tmp_path, body))
    assert "> " not in text


def test_document_wide_indent_is_layout_not_quoting(tmp_path):
    # Every paragraph indented by hand: the indent is the page layout.
    ppr = '<w:pStyle w:val="MainBodycont"/><w:ind w:left="720"/>'
    body = "".join(_ppr_p(f"Paragraph {n}.", ppr) for n in range(4))
    text, summary = extract(_template_docx(tmp_path, body))
    assert "> " not in text
    assert summary["block_quotes"] == 0


def test_no_styles_part_marks_nothing(tmp_path):
    docx = make_docx(tmp_path, _p("Plain one.") + _p("Plain two."))
    text, summary = extract(docx)
    assert text == "Plain one.\n\nPlain two.\n"
    assert summary["headings"] == 0 and summary["block_quotes"] == 0


# ---------------------------------------------------------------------------
# paragraph_numbers: the map apply_edits.py uses to resolve an edit's "para"
# ---------------------------------------------------------------------------

def test_paragraph_numbers_follow_synthesized_numbering(tmp_path):
    import defusedxml.minidom
    from extract_text import paragraph_numbers
    body = (
        _styled_p("State v. Doe", "Caption")
        + _styled_p("Introduction.", "MainBody")
        + _styled_p("", "Heading1")
        + _styled_p("Facts.", "MainBody")
        + _styled_p("A quoted passage.", "BlockQuote")
        + _styled_p("", "Heading2")
        + _styled_p("Analysis.", "MainBody")
    )
    path = _template_docx(tmp_path, body)
    with zipfile.ZipFile(path) as zf:
        dom = defusedxml.minidom.parseString(zf.read("word/document.xml"))
        numbers = paragraph_numbers(dom, zf.read("word/numbering.xml"),
                                    zf.read("word/styles.xml"))
    # Caption, headings and the block quote have no number of their own; a
    # heading numeral ("I", "A") is never mistaken for a paragraph number.
    assert [n for _p, n in numbers] == [None, 1, None, 2, None, None, 3]
    # The same numbers extract() prints.
    text, _summary = extract(path)
    assert [ln[:5] for ln in text.split("\n\n") if ln.startswith("[¶")] == [
        "[¶1] ", "[¶2] ", "[¶3] "]


def test_paragraph_numbers_read_literal_markers(tmp_path):
    import defusedxml.minidom
    from extract_text import paragraph_numbers
    body = _p("Caption") + _p("[¶1] One.") + _p("[¶ 2] Two.") + _p("¶3 Three.")
    path = make_docx(tmp_path, body)
    with zipfile.ZipFile(path) as zf:
        dom = defusedxml.minidom.parseString(zf.read("word/document.xml"))
    assert [n for _p, n in paragraph_numbers(dom)] == [None, 1, 2, 3]
