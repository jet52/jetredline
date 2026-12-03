"""Tests for pass_results.py.

The script copies what the delegated passes wrote into the deliverables. Its
failure mode is a report that silently lacks a section, so the tests that
matter are the ones on missing and unreadable inputs.
"""

import json
import subprocess
import sys
from pathlib import Path

import pass_results

SCRIPT = Path(pass_results.__file__)


def run(*args):
    proc = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                          capture_output=True, text=True)
    return proc.returncode, proc.stdout


# --- facts -------------------------------------------------------------------

LEDGER_A = [
    {"para": "12", "claim": "Doe moved to suppress on March 3.",
     "draft_quote": "moved to suppress", "result": "Verified", "note": "",
     "sources": [{"raw": "R45, p. 1", "item": "R45", "page": 1,
                  "quote": "moves to suppress"}]},
    {"para": "3", "claim": "The jury convicted on both counts.",
     "result": "Discrepancy", "note": "Verdict shows count 1 only | see R90.",
     "sources": [{"item": "R90", "page": 2}]},
]
LEDGER_B = [
    {"para": "7, 9", "claim": "No objection was made.", "result": "Unverified",
     "note": "Transcript\nnot located.", "sources": []},
]


def test_facts_merges_shards_in_paragraph_order_and_counts(tmp_path):
    a, b = tmp_path / "facts-1.json", tmp_path / "facts-2.json"
    a.write_text(json.dumps(LEDGER_A))
    b.write_text(json.dumps({"claims": LEDGER_B}))
    out, table = tmp_path / "facts.json", tmp_path / "results" / "pass4.md"
    status, stdout = run("facts", a, b, "--out", out, "--table", table)
    assert status == 0, stdout
    merged = json.loads(out.read_text())
    assert [c["para"] for c in merged] == ["3", "7, 9", "12"]
    # The ledger objects pass through untouched: cite_review.py reads them.
    assert merged[2]["sources"][0]["quote"] == "moves to suppress"
    text = table.read_text()
    assert text.splitlines()[0] == "| ¶ | Claim | Source Document(s) | Result | Notes |"
    assert ("**Summary:** 3 facts checked. 1 verified. 1 discrepancies. "
            "1 unverified.") in text
    # A pipe or a line break in a note must not break the table.
    assert "count 1 only \\| see R90." in text
    assert "Transcript not located." in text
    assert "| R90, p. 2 |" in text


def test_facts_unreadable_ledger_is_reported_not_skipped(tmp_path):
    a = tmp_path / "facts-1.json"
    a.write_text(json.dumps(LEDGER_A))
    status, stdout = run("facts", a, tmp_path / "facts-2.json",
                         "--table", tmp_path / "pass4.md")
    assert status == 1
    assert "INCOMPLETE" in stdout
    assert (tmp_path / "pass4.md").exists()


def test_facts_composite_claim_names_its_evidence_table(tmp_path):
    # A composite claim has no "sources": they are the cells of its table.
    ledger = [{
        "para": "9", "claim": "Doe appeared at two hearings.",
        "result": "Verified (enumerated 2 of 2)", "note": "",
        "evidence": {"kind": "count", "expected": 2, "unit": "hearing",
                     "columns": ["Judge"],
                     "rows": [
                         {"label": "Jan. 6", "cells": {"Judge": {
                             "value": "Olson", "item": "R12", "page": 1}}},
                         {"label": "Feb. 3", "cells": {"Judge": {
                             "value": "Berg", "item": "R14", "page": 1}}}],
                     "completeness": {"basis": "clerk's index", "item": "R36"}},
    }]
    a = tmp_path / "facts-pass4.json"
    a.write_text(json.dumps(ledger))
    out, table = tmp_path / "facts.json", tmp_path / "pass4.md"
    status, stdout = run("facts", a, "--out", out, "--table", table)
    assert status == 0, stdout
    text = table.read_text()
    assert "| evidence table, 2 rows: R12, R14, R36 |" in text
    # The qualifier survives, and the claim still counts as verified.
    assert "| Verified (enumerated 2 of 2) |" in text
    assert "1 verified." in text
    assert json.loads(out.read_text())[0]["evidence"]["expected"] == 2


# --- via ---------------------------------------------------------------------

PASS3B = """\
| ¶ | Citation | Type | Caption Check | Quote Check | Supports? | Via | Source Link | Notes |
|---|----------|------|---------------|-------------|-----------|-----|-------------|-------|
| 5 | *Tracey v. Tracey*, 2023 ND 219, ¶ 5 | Opinion | Matches | Verified | Supports | ndlaw | [2023 ND 219](https://www.ndcourts.gov/supreme-court/opinions/1) | |
| 6 | N.D.C.C. § 14-05-24 | Statute | N/A | No quote | Supports | ndlaw | [N.D.C.C. § 14-05-24](https://ndlegis.gov/cencode/t14c05.pdf) | |
| 8 | *Whalen v. United States*, 445 U.S. 684 (1980) | Opinion | Matches | No quote | Partially | CourtListener | [445 U.S. 684](https://www.courtlistener.com/x) | a \\| b |
| 9 | *Ghost v. Case*, 2031 ND 1 | Opinion | N/A | Not found | — | not found | [2031 ND 1](https://example.invalid) | UNVERIFIED |

**Summary:** 4 ND citations checked.
"""


def test_via_keys_on_the_normalized_cite_and_the_cite_as_written(tmp_path):
    src, out = tmp_path / "pass3b.md", tmp_path / "via.json"
    src.write_text(PASS3B)
    status, stdout = run("via", src, "--out", out)
    assert status == 0, stdout
    via = json.loads(out.read_text())
    assert via["2023 ND 219"] == "ndlaw"
    assert via["445 U.S. 684"] == "CourtListener"
    assert via["N.D.C.C. § 14-05-24"] == "ndlaw"
    assert via["Tracey v. Tracey, 2023 ND 219, ¶ 5"] == "ndlaw"
    # "not found" is the absence of a tier, not a tier.
    assert "2031 ND 1" not in via


def test_via_without_a_table_writes_nothing(tmp_path):
    src, out = tmp_path / "pass3b.md", tmp_path / "via.json"
    src.write_text("No ND citations in this draft.\n")
    status, stdout = run("via", src, "--out", out)
    assert status == 1
    assert not out.exists()


# --- render ------------------------------------------------------------------

ANALYSIS = """\
## Fact Check

<!-- include: pass4 -->

## Citation Verification

  <!-- include: pass3b.md -->

Negative-treatment check: none flagged.
"""


def test_render_splices_results_in_place(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    (results / "pass4.md").write_text("| ¶ | Claim |\n|---|---|\n| 1 | x |\n")
    (results / "pass3b.md").write_text(PASS3B)
    doc = tmp_path / "x-ANALYSIS.md"
    doc.write_text(ANALYSIS)
    status, stdout = run("render", doc, "--results-dir", results)
    assert status == 0, stdout
    text = doc.read_text()
    assert "<!--" not in text
    assert "## Fact Check\n\n| ¶ | Claim |" in text
    assert "*Tracey v. Tracey*, 2023 ND 219" in text
    assert text.rstrip().endswith("Negative-treatment check: none flagged.")
    # Idempotent: a second run finds nothing to do and changes nothing.
    status, stdout = run("render", doc, "--results-dir", results)
    assert status == 0 and doc.read_text() == text


def test_render_missing_results_leaves_a_visible_notice(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    (results / "pass4.md").write_text("table\n")
    doc = tmp_path / "x-ANALYSIS.md"
    doc.write_text(ANALYSIS)
    status, stdout = run("render", doc, "--results-dir", results)
    assert status == 1
    assert "MISSING pass3b.md" in stdout
    text = doc.read_text()
    assert "results file `pass3b.md` is missing" in text
    assert "<!--" not in text


def test_render_drops_a_results_file_title_and_demotes_its_headings(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    (results / "pass4.md").write_text("| a |\n|---|\n| 1 |\n")
    (results / "pass3b.md").write_text(
        "## Pass 3B: ND Citation Verification\n\nIntro line.\n\n| a |\n|---|\n"
        "| 1 |\n\n## Summary\n\n3 checked.\n\n#### Deep\n\n```\n## not a heading\n```\n")
    doc = tmp_path / "x-ANALYSIS.md"
    doc.write_text(ANALYSIS)
    status, stdout = run("render", doc, "--results-dir", results)
    assert status == 0, stdout
    text = doc.read_text()
    assert "Pass 3B: ND Citation Verification" not in text
    assert "## Citation Verification\n\nIntro line." in text
    assert "\n### Summary\n" in text and "\n## Summary" not in text
    assert "\n#### Deep\n" in text and "\n## not a heading\n" in text
    # A file that starts with its table keeps every line.
    assert "## Fact Check\n\n| a |" in text
