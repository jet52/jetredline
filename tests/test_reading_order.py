"""Tests for reading_order.py: stored order on pages poppler shatters."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

import pdf_text_sidecars as S
import pdfsource
import reading_order as R

FIXTURE = Path(__file__).parent / "fixtures" / "fragmented_transcript.pdf"
PHRASE = "THE WITNESS: I drove it in the pickup. I looked"

needs_poppler = pytest.mark.skipif(shutil.which("pdftotext") is None,
                                   reason="pdftotext (poppler) not installed")


def squash(s):
    return " ".join(s.split())


def plain_pdftotext(pdf, page):
    out = subprocess.run(["pdftotext", "-f", str(page), "-l", str(page),
                          str(pdf), "-"], capture_output=True, check=True)
    return out.stdout.decode("utf-8", "replace").split("\f")[0]


# --- pure functions -------------------------------------------------------

def test_split_pages_drops_only_the_final_form_feed_piece():
    assert R.split_pages("a\fb\f") == ["a", "b"]
    # An empty page inside the document keeps its slot.
    assert R.split_pages("a\f\fc\f") == ["a", "", "c"]
    # An empty last page is still a page.
    assert R.split_pages("a\f\f") == ["a", ""]
    assert R.split_pages("no form feed") == ["no form feed"]


def test_flow_stats_from_bbox_counts_per_page():
    html = (
        '<doc><page width="612"><flow><block><line>'
        '<word xMin="1">a</word><word xMin="2">b</word></line></block></flow>'
        '</page><page width="612"><flow><block><line><word xMin="1">c</word>'
        '</line></block></flow><flow><block><line><word xMin="9">d</word>'
        '</line></block></flow></page></doc>')
    assert R.flow_stats_from_bbox(html) == [(1, 2), (2, 2)]


def test_is_fragmented_thresholds():
    assert R.is_fragmented(210, 222)           # a shattered transcript page
    assert not R.is_fragmented(3, 472)         # an order
    assert not R.is_fragmented(11, 22)         # exactly half is not over it
    assert R.is_fragmented(12, 22)
    assert not R.is_fragmented(19, 19)         # too short to judge


def test_merge_pages_replaces_only_flagged_pages():
    layout = ["L1", "L2", "L3"]
    raw = ["R1", "R2", "R3"]
    pages, done = R.merge_pages(layout, raw, [2], start=1)
    assert pages == ["L1", "R2", "L3"] and done == [2]
    # Absolute page numbers with an offset start; out-of-range is ignored.
    pages, done = R.merge_pages(layout, raw, [11, 99], start=10)
    assert pages == ["L1", "R2", "L3"] and done == [11]
    assert layout == ["L1", "L2", "L3"]        # input not mutated


def test_page_ranges():
    assert R.page_ranges([3, 7, 8, 9, 12]) == "3, 7-9, 12"
    assert R.page_ranges([119, 120, 121]) == "119-121"
    assert R.page_ranges([]) == ""


def test_falls_back_to_layout_text_when_the_check_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "pdftotext_pages",
                        lambda pdf, first=None, last=None, raw=False,
                        timeout=300: ["one", "two"])
    monkeypatch.setattr(R, "page_flow_stats", lambda *a, **k: None)
    assert R.read_pages(tmp_path / "x.pdf") == (["one", "two"], [])
    # A page-count mismatch between the checks is not guessed at either.
    monkeypatch.setattr(R, "page_flow_stats",
                        lambda *a, **k: [(200, 210)])
    assert R.read_pages(tmp_path / "x.pdf") == (["one", "two"], [])


def test_none_when_pdftotext_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "_pdftotext_bin", lambda: None)
    assert R.read_pages(tmp_path / "x.pdf") is None
    assert R.fragmented_pages(tmp_path / "x.pdf") is None


# --- against the fixture --------------------------------------------------

@needs_poppler
def test_fixture_still_reproduces_the_failure():
    """Guards the fixture: if a poppler release stops shattering the page,
    the other tests here no longer prove anything."""
    if PHRASE in squash(plain_pdftotext(FIXTURE, 2)):
        pytest.skip("this poppler reads the fixture's transcript page in "
                    "order; the fixture no longer exercises the bug")
    assert R.fragmented_pages(FIXTURE) == [2]


@needs_poppler
def test_read_pages_restores_the_transcript_and_leaves_prose_alone():
    pages, reordered = R.read_pages(FIXTURE)
    assert reordered == [2]
    assert len(pages) == 3
    assert PHRASE in squash(pages[1])
    assert "THE WITNESS: That is fair. I could not see it from there." in squash(pages[1])
    assert pages[0] == plain_pdftotext(FIXTURE, 1)
    assert pages[2] == plain_pdftotext(FIXTURE, 3)


@needs_poppler
def test_read_pages_on_a_range_uses_absolute_page_numbers():
    pages, reordered = R.read_pages(FIXTURE, 2, 3)
    assert reordered == [2]
    assert len(pages) == 2
    assert PHRASE in squash(pages[0])
    pages, reordered = R.read_pages(FIXTURE, 3, 3)
    assert reordered == [] and len(pages) == 1


@needs_poppler
def test_cli_reports_the_fragmented_page(capsys):
    assert R.main.__module__ == "reading_order"
    import sys
    argv = sys.argv
    sys.argv = ["reading_order.py", str(FIXTURE)]
    try:
        assert R.main() == 0
    finally:
        sys.argv = argv
    out = capsys.readouterr().out
    assert "FRAGMENTED" in out and "(2)" in out


# --- callers --------------------------------------------------------------

@needs_poppler
def test_sidecar_holds_the_transcript_in_order(tmp_path):
    pdf = tmp_path / "R20 - Transcript.pdf"
    shutil.copy(FIXTURE, pdf)
    result = S.write_sidecar(pdf, scan=False)
    assert result["status"] == "written"
    assert result["method"] == "pdftotext"
    assert result["reordered"] == [2]
    assert result["pages"] == 3
    text = (tmp_path / "R20 - Transcript.txt").read_text()
    assert PHRASE in squash(text.split("\f")[1])


@needs_poppler
def test_sidecar_from_before_reading_order_is_rewritten(tmp_path):
    pdf = tmp_path / "t.pdf"
    shutil.copy(FIXTURE, pdf)
    old = S.READING_ORDER_SINCE - 86400
    os.utime(pdf, (old - 100, old - 100))
    sidecar = tmp_path / "t.txt"
    sidecar.write_text("stale scrambled text")
    os.utime(sidecar, (old, old))            # newer than the PDF, but stale
    assert S.write_sidecar(pdf, scan=False)["status"] == "written"
    assert PHRASE in squash(sidecar.read_text())
    # Written now, so the next run keeps it.
    assert S.write_sidecar(pdf, scan=False)["status"] == "kept"


@needs_poppler
def test_pdfsource_page_text_and_all_pages_text():
    assert PHRASE in squash(pdfsource.page_text(FIXTURE, 2, ocr_fallback=False))
    pages = pdfsource._all_pages_text(FIXTURE)
    assert [n for n, _ in pages] == [1, 2, 3]
    assert PHRASE in squash(pages[1][1])
    sub = pdfsource._all_pages_text(FIXTURE, 2, 3)
    assert [n for n, _ in sub] == [2, 3]
    assert PHRASE in squash(sub[0][1])
