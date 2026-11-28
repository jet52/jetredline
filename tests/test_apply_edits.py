"""Regression tests for apply_edits.py — rId collisions and skip atomicity."""

import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent / "skills" / "jetredline"
APPLY_EDITS = SKILL_DIR / "apply_edits.py"

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType='
    '"application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType='
    '"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '</Types>'
)

_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns='
    '"http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    '</Relationships>'
)

_DOC_HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document'
    ' xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<w:body>'
)
_DOC_FOOTER = '</w:body></w:document>'


def make_docx(tmp_path, body_xml, name="input.docx"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("word/_rels/document.xml.rels", _RELS)
        zf.writestr("word/document.xml", _DOC_HEADER + body_xml + _DOC_FOOTER)
    return path


def run_apply_edits(tmp_path, docx, edits, extra_args=()):
    edits_path = tmp_path / "edits.json"
    edits_path.write_text(json.dumps(edits))
    output = tmp_path / "output.docx"
    proc = subprocess.run(
        [sys.executable, str(APPLY_EDITS), "--input", str(docx),
         "--edits", str(edits_path), "--output", str(output), *extra_args],
        capture_output=True, text=True)
    summary = json.loads(proc.stdout)
    return proc, summary, output


def test_comment_then_hyperlink_no_rid_collision(tmp_path):
    """Comment rels and hyperlink rels must draw from one Id sequence."""
    body = (
        '<w:p><w:r><w:t xml:space="preserve">See Tracey v. Tracey, '
        '2023 ND 219, for the standard.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    edits = [
        {"type": "comment", "para": 1, "anchor": "the standard",
         "comment": "Cite the paragraph."},
        {"type": "hyperlink", "para": 1, "anchor": "2023 ND 219",
         "url": "https://www.ndcourts.gov/supreme-court/opinion/2023ND219"},
    ]
    proc, summary, output = run_apply_edits(tmp_path, docx, edits)
    assert summary["edits_applied"] == 2, summary

    with zipfile.ZipFile(output) as zf:
        rels = zf.read("word/_rels/document.xml.rels").decode("utf-8")
    ids = re.findall(r'Id="(rId\d+)"', rels)
    assert len(ids) == len(set(ids)), f"duplicate relationship Ids: {ids}"
    assert 'TargetMode="External"' in rels          # hyperlink rel present
    assert "comments.xml" in rels                    # comment rels present


def test_skipped_replace_leaves_document_untouched(tmp_path):
    """A replace spanning into an existing tracked change must not mutate
    anything before reporting 'skipped'."""
    body = (
        '<w:p><w:r><w:t xml:space="preserve">The court finds </w:t></w:r>'
        '<w:ins w:id="90" w:author="Editor" w:date="2026-01-01T00:00:00Z">'
        '<w:r><w:t xml:space="preserve">clearly </w:t></w:r></w:ins>'
        '<w:r><w:t>erroneous conduct.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    # Match spans the plain first run AND the run inside w:ins.
    edits = [{"type": "replace", "para": 1,
              "old": "finds clearly erroneous",
              "new": "concludes clearly erroneous"}]
    proc, summary, output = run_apply_edits(tmp_path, docx, edits)
    assert summary["edits_skipped"] == 1, summary
    assert summary["edits_applied"] == 0

    with zipfile.ZipFile(output) as zf:
        doc = zf.read("word/document.xml").decode("utf-8")
    assert "<w:del" not in doc                       # nothing marked deleted
    assert "The court finds " in doc                 # first run not split
    assert doc.count("<w:r>") == 3                   # run structure intact


def test_plain_replace_still_works(tmp_path):
    body = (
        '<w:p><w:r><w:t xml:space="preserve">It is well settled that '
        'the court must consider the factors.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    edits = [{"type": "replace", "para": 1,
              "old": "It is well settled that the court",
              "new": "The court"}]
    proc, summary, output = run_apply_edits(tmp_path, docx, edits)
    assert summary["edits_applied"] == 1, summary
    with zipfile.ZipFile(output) as zf:
        doc = zf.read("word/document.xml").decode("utf-8")
    assert "<w:del " in doc and "<w:ins " in doc
    assert "The court" in doc


# ---------------------------------------------------------------------------
# --normalize-nbsp
# ---------------------------------------------------------------------------

NBSP = " "


def _doc_text(output):
    with zipfile.ZipFile(output) as zf:
        return zf.read("word/document.xml").decode("utf-8")


def test_nbsp_off_by_default(tmp_path):
    body = (
        '<w:p><w:r><w:t xml:space="preserve">See 2024 ND 156, ¶ 12; '
        'N.D.C.C. § 32-15-22.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(tmp_path, docx, [])
    assert summary["nbsp_normalized"] == 0, summary
    doc = _doc_text(output)
    assert "¶ 12" in doc
    assert NBSP not in doc


def test_nbsp_normalizes_untracked(tmp_path):
    body = (
        '<w:p><w:r><w:t xml:space="preserve">See 2024 ND 156, ¶ 12, '
        '¶¶ 6-8; N.D.C.C. § 32-15-22; '
        '§§ 1-2.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(
        tmp_path, docx, [], extra_args=["--normalize-nbsp"])
    assert summary["nbsp_normalized"] == 4, summary
    doc = _doc_text(output)
    assert f"¶{NBSP}12" in doc
    assert f"¶¶{NBSP}6-8" in doc
    assert f"§{NBSP}32-15-22" in doc
    assert f"§§{NBSP}1-2" in doc
    # Untracked: no revision markup introduced
    assert "<w:del " not in doc and "<w:ins " not in doc


def test_nbsp_spans_run_boundary(tmp_path):
    """The symbol and its space may sit in different runs."""
    body = (
        '<w:p><w:r><w:t>¶</w:t></w:r>'
        '<w:r><w:t xml:space="preserve"> 12</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(
        tmp_path, docx, [], extra_args=["--normalize-nbsp"])
    assert summary["nbsp_normalized"] == 1, summary
    assert f"{NBSP}12" in _doc_text(output)


def test_nbsp_is_idempotent(tmp_path):
    body = (
        f'<w:p><w:r><w:t xml:space="preserve">See ¶{NBSP}12 and '
        f'§ 4.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(
        tmp_path, docx, [], extra_args=["--normalize-nbsp"])
    assert summary["nbsp_normalized"] == 1, summary


def test_nbsp_leaves_deleted_text_alone(tmp_path):
    """Struck text stays as the author wrote it; insertions are normalized."""
    body = (
        '<w:p>'
        '<w:del w:id="900" w:author="A" w:date="2024-01-01T00:00:00Z">'
        '<w:r><w:delText xml:space="preserve">¶ 5</w:delText></w:r>'
        '</w:del>'
        '<w:ins w:id="901" w:author="A" w:date="2024-01-01T00:00:00Z">'
        '<w:r><w:t xml:space="preserve">¶ 6</w:t></w:r>'
        '</w:ins>'
        '</w:p>'
    )
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(
        tmp_path, docx, [], extra_args=["--normalize-nbsp"])
    assert summary["nbsp_normalized"] == 1, summary
    doc = _doc_text(output)
    assert "¶ 5</w:delText>" in doc
    assert f"¶{NBSP}6" in doc


def test_nbsp_skips_record_cites(tmp_path):
    """N.D.R.App.P. 30 record cites take no space, so nothing to replace."""
    body = '<w:p><w:r><w:t>R45:12:¶15</w:t></w:r></w:p>'
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(
        tmp_path, docx, [], extra_args=["--normalize-nbsp"])
    assert summary["nbsp_normalized"] == 0, summary


def test_repeated_old_span_reports_match_count(tmp_path):
    body = (
        '<w:p><w:r><w:t xml:space="preserve">Because the court weighed it, '
        'the court did not err.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    edits = [{"type": "replace", "para": 1,
              "old": "the court", "new": "the district court"}]
    proc, summary, output = run_apply_edits(tmp_path, docx, edits)
    assert summary["edits_applied"] == 1, summary
    assert summary["edit_results"][0]["matches"] == 2, summary


# ---------------------------------------------------------------------------
# Extraction markers copied into an edit ("> " block quote, "# " heading)
# ---------------------------------------------------------------------------

def _para(text):
    return f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def test_copied_block_quote_marker_is_stripped(tmp_path):
    docx = make_docx(tmp_path, _para("The court erred in its ruling."))
    _proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "old": "> The court erred", "new": "> The court was wrong"},
    ])
    assert summary["edit_results"][0]["status"] == "ok", summary
    xml = zipfile.ZipFile(output).read("word/document.xml").decode()
    assert "The court was wrong" in xml
    assert "&gt;" not in xml


def test_copied_heading_marker_is_stripped_from_a_comment_anchor(tmp_path):
    docx = make_docx(tmp_path, _para("STANDARD OF REVIEW") + _para("Body."))
    _proc, summary, _ = run_apply_edits(tmp_path, docx, [
        {"type": "comment", "anchor": "## STANDARD OF REVIEW",
         "comment": "Consider a more specific heading."},
    ])
    assert summary["edit_results"][0]["status"] == "ok", summary


def test_literal_marker_text_in_the_draft_is_left_alone(tmp_path):
    docx = make_docx(tmp_path, _para("&gt; 50 percent of the vote."))
    _proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "old": "> 50 percent", "new": "More than 50 percent"},
    ])
    assert summary["edit_results"][0]["status"] == "ok", summary
    xml = zipfile.ZipFile(output).read("word/document.xml").decode()
    assert "More than 50 percent" in xml


# ---------------------------------------------------------------------------
# Smart and straight quotes match each other
# ---------------------------------------------------------------------------

def test_straight_quotes_in_old_find_smart_quotes_in_the_draft(tmp_path):
    docx = make_docx(tmp_path, _para(
        "The court called it \u201cclearly erroneous\u201d and the "
        "State\u2019s argument failed."))
    _proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "old": 'it "clearly erroneous" and',
         "new": "it clearly erroneous, and"},
        {"type": "comment", "anchor": "State's argument",
         "comment": "Which argument?"},
    ])
    assert [r["status"] for r in summary["edit_results"]] == ["ok", "ok"], summary
    xml = zipfile.ZipFile(output).read("word/document.xml").decode()
    # The deleted text keeps the draft's own smart quotes.
    assert re.search(r"<w:delText[^>]*>[^<]*\u201cclearly erroneous\u201d", xml)
    assert "it clearly erroneous, and" in xml


def test_smart_quotes_in_old_find_straight_quotes_in_the_draft(tmp_path):
    docx = make_docx(tmp_path, _para('He said "no" twice.'))
    _proc, summary, _ = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "old": "said \u201cno\u201d twice",
         "new": "refused twice"},
    ])
    assert summary["edit_results"][0]["status"] == "ok", summary


# ---------------------------------------------------------------------------
# Hyperlink edits open in LibreOffice (render check; skipped without soffice)
# ---------------------------------------------------------------------------

def test_hyperlink_edit_survives_libreoffice(tmp_path):
    """A hyperlink edit, next to a tracked change, opens in LibreOffice and
    comes out of its PDF export as a link annotation carrying the URL."""
    import shutil

    import pytest
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        pytest.skip("LibreOffice not on PATH")
    pypdf = pytest.importorskip("pypdf")

    url = "https://www.ndcourts.gov/supreme-court/opinions/1"
    docx = make_docx(tmp_path, _para(
        "We said so in Smith v. Jones, 2023 ND 219, and it is well settled."))
    # make_docx writes only the parts apply_edits.py reads. LibreOffice also
    # needs the package relationship that names the main document.
    with zipfile.ZipFile(docx, "a") as zf:
        zf.writestr("_rels/.rels", (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="word/document.xml"/>'
            '</Relationships>'))
    _proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "hyperlink", "para": 1, "anchor": "2023 ND 219", "url": url},
        {"type": "replace", "para": 1, "old": "it is well settled",
         "new": "we say so again"},
    ])
    assert [r["status"] for r in summary["edit_results"]] == ["ok", "ok"], summary

    profile = tmp_path / "lo-profile"
    proc = subprocess.run(
        [soffice, f"-env:UserInstallation=file://{profile}", "--headless",
         "--convert-to", "pdf", "--outdir", str(tmp_path), str(output)],
        capture_output=True, text=True, timeout=120)
    pdf = tmp_path / (Path(output).stem + ".pdf")
    assert pdf.is_file(), proc.stderr or proc.stdout

    uris = []
    for page in pypdf.PdfReader(str(pdf)).pages:
        for annot in page.get("/Annots") or []:
            annot = annot.get_object()
            if annot.get("/Subtype") == "/Link":
                uris.append((annot.get("/A") or {}).get("/URI"))
    assert uris == [url]
