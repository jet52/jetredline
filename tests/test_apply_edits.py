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
    assert summary["nbsp_skipped_record_cites"] == 0, summary


def test_nbsp_does_not_entrench_spaced_record_cite(tmp_path):
    """R45:12:¶ 15 is wrong under Rule 30; the fix is deletion, so the
    normalizer must leave the ordinary space for the reviewer, not make it
    nonbreaking.  A case-law ¶ in the same paragraph is still normalized."""
    body = (
        '<w:p><w:r><w:t xml:space="preserve">(R45:12:¶ 15; '
        'CV-0012 R19:2:¶¶ 7-14). See 2024 ND 156, ¶ 12.</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(
        tmp_path, docx, [], extra_args=["--normalize-nbsp"])
    assert summary["nbsp_normalized"] == 1, summary
    assert summary["nbsp_skipped_record_cites"] == 2, summary
    doc = _doc_text(output)
    assert "R45:12:¶ 15" in doc
    assert "R19:2:¶¶ 7-14" in doc
    assert f"156, ¶{NBSP}12" in doc


def test_nbsp_record_cite_split_across_runs(tmp_path):
    """The record-cite guard works over the paragraph's joined text."""
    body = (
        '<w:p><w:r><w:t>(R45:12:</w:t></w:r>'
        '<w:r><w:t xml:space="preserve">¶ 15)</w:t></w:r></w:p>'
    )
    docx = make_docx(tmp_path, body)
    proc, summary, output = run_apply_edits(
        tmp_path, docx, [], extra_args=["--normalize-nbsp"])
    assert summary["nbsp_normalized"] == 0, summary
    assert summary["nbsp_skipped_record_cites"] == 1, summary
    assert NBSP not in _doc_text(output)


def test_count_nbsp_classifies(tmp_path):
    md = tmp_path / "draft.md"
    md.write_text(
        "¶ 3 The court found (R45:12:¶ 15; R46:2:¶8). "
        f"See 2024 ND 156, ¶ 12; N.D.C.C. § 1-02-02; ¶{NBSP}4; "
        f"(R47:1:¶{NBSP}2).\n",
        encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(APPLY_EDITS), "--count-nbsp", str(md)],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    # case law: "¶ 3", "¶ 12", "§ 1-02-02"; record: "R45...¶ 15", "R47...¶ 2"
    assert json.loads(proc.stdout) == {"case_law": 3, "record_cites": 2}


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


# ---------------------------------------------------------------------------
# "para" is the ¶ number a reader sees, not a count of Word paragraphs
# ---------------------------------------------------------------------------

_NUMBERED_BODY = (
    _para("State v. Doe")
    + _para("Tufte, Justice.")
    + _para("[¶1] Doe appeals. See id. We affirm.")
    + _para("A block quote under the first paragraph, citing Roe, ¶ 6.")
    + _para("[¶2] The court found facts. See id. Roe, ¶ 6.")
    + _para("[¶3] Doe argues the court erred. Roe, ¶ 6.")
)


def _changed_paragraphs(output):
    """Text of each paragraph that carries a tracked deletion."""
    with zipfile.ZipFile(output) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
    out = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S):
        if "<w:del " in p:
            out.append("".join(re.findall(
                r"<w:(?:t|delText)[^>]*>([^<]*)</w:(?:t|delText)>", p)))
    return out


def test_para_is_the_paragraph_number_not_the_word_index(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    # "See id." is in ¶1 and ¶2.  ¶2 is the fifth Word paragraph.
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "para": 2, "old": "See id.", "new": "Id."}])
    assert proc.returncode == 0, proc.stdout
    changed = _changed_paragraphs(output)
    assert len(changed) == 1 and changed[0].startswith("[¶2]")
    assert "message" not in summary["edit_results"][0]


def test_para_covers_the_block_quote_that_follows_it(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    # "Roe, ¶ 6." is in the block quote under ¶1 and in ¶2 and ¶3.
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "para": 1, "old": "¶ 6.", "new": "¶ 7."}])
    assert proc.returncode == 0, proc.stdout
    changed = _changed_paragraphs(output)
    assert len(changed) == 1 and changed[0].startswith("A block quote")


def test_wrong_para_with_one_match_elsewhere_is_applied_and_reported(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "para": 1, "old": "argues the court erred",
         "new": "argues error"}])
    assert proc.returncode == 0, proc.stdout
    result = summary["edit_results"][0]
    assert result["status"] == "ok"
    assert "not in ¶ 1" in result["message"]
    assert result["para_found"] == 3


def test_wrong_para_with_several_matches_fails_instead_of_guessing(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    # ¶ 9 does not exist; the span is in three paragraphs.
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "para": 9, "old": "¶ 6.", "new": "¶ 7."}])
    assert proc.returncode == 1
    result = summary["edit_results"][0]
    assert result["status"] == "error"
    assert "3 paragraphs" in result["message"]
    assert _changed_paragraphs(output) == []


def test_no_para_and_several_matches_fails(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "old": "See id.", "new": "Id."}])
    assert proc.returncode == 1
    assert _changed_paragraphs(output) == []


def test_unnumbered_text_needs_no_para(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "old": "Tufte, Justice.", "new": "TUFTE, Justice."}])
    assert proc.returncode == 0, proc.stdout
    assert len(_changed_paragraphs(output)) == 1


def test_draft_without_paragraph_numbers_keeps_word_index(tmp_path):
    docx = make_docx(tmp_path, _para("One. Same words.") + _para("Two. Same words."))
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "replace", "para": 2, "old": "Same words.", "new": "Other."}])
    assert proc.returncode == 0, proc.stdout
    changed = _changed_paragraphs(output)
    assert len(changed) == 1 and changed[0].startswith("Two.")


def test_comment_anchor_follows_the_same_rule(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    proc, summary, output = run_apply_edits(tmp_path, docx, [
        {"type": "comment", "para": 3, "anchor": "Roe", "comment": "Check."}])
    assert proc.returncode == 0, proc.stdout
    with zipfile.ZipFile(output) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
    paras = re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S)
    marked = [p for p in paras if "commentRangeStart" in p]
    assert len(marked) == 1 and "[¶3]" in marked[0]


def test_several_edits_files_apply_as_one_run(tmp_path):
    docx = make_docx(tmp_path, _NUMBERED_BODY)
    first = tmp_path / "edits-pass2.json"
    second = tmp_path / "edits-main.json"
    first.write_text(json.dumps([
        {"type": "replace", "para": 1, "old": "We affirm.", "new": "Affirmed."}]))
    second.write_text(json.dumps([
        {"type": "replace", "para": 3, "old": "the court erred", "new": "error"},
        {"type": "comment", "para": 2, "anchor": "found facts", "comment": "Which?"}]))
    output = tmp_path / "output.docx"
    proc = subprocess.run(
        [sys.executable, str(APPLY_EDITS), "--input", str(docx),
         "--edits", str(first), str(second), "--output", str(output)],
        capture_output=True, text=True)
    summary = json.loads(proc.stdout)
    assert proc.returncode == 0, proc.stdout
    assert summary["edits_total"] == 3 and summary["edits_applied"] == 3
    assert [(r["source"], r["source_index"]) for r in summary["edit_results"]] == [
        ("edits-pass2.json", 0), ("edits-main.json", 0), ("edits-main.json", 1)]
    assert len(_changed_paragraphs(output)) == 2
