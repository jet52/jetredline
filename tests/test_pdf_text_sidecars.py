"""Tests for pdf_text_sidecars.py: one text extraction per PDF per run."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pypdf import PdfWriter

import pdf_page_grep
import pdf_text_sidecars as S

SCRIPT = Path(S.__file__)


def blank_pdf(path, pages=2):
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(612, 792)
    w.write(str(path))
    return path


@pytest.fixture
def fake_text(monkeypatch):
    """Stand in for the extractors: text keyed by file name, calls counted."""
    calls = []
    texts = {}

    def fake(pdf):
        calls.append(Path(pdf).name)
        return texts.get(Path(pdf).name, "page one\fpage two"), "fake"

    monkeypatch.setattr(S, "extract_text", fake)
    return texts, calls


def test_writes_a_sidecar_and_keeps_it_on_the_second_run(tmp_path, fake_text):
    _texts, calls = fake_text
    pdf = blank_pdf(tmp_path / "R12 - Order.pdf")
    first = S.write_sidecar(pdf)
    assert first["status"] == "written"
    assert first["pages"] == 2
    assert (tmp_path / "R12 - Order.txt").read_text() == "page one\fpage two"
    second = S.write_sidecar(pdf)
    assert second["status"] == "kept"
    assert calls == ["R12 - Order.pdf"]          # extracted exactly once


def test_force_rewrites(tmp_path, fake_text):
    _texts, calls = fake_text
    pdf = blank_pdf(tmp_path / "a.pdf")
    S.write_sidecar(pdf)
    assert S.write_sidecar(pdf, force=True)["status"] == "written"
    assert len(calls) == 2


def test_sidecar_older_than_its_pdf_is_rewritten(tmp_path, fake_text):
    pdf = blank_pdf(tmp_path / "a.pdf")
    S.write_sidecar(pdf)
    old = pdf.stat().st_mtime - 100
    os.utime(tmp_path / "a.txt", (old, old))
    assert S.write_sidecar(pdf)["status"] == "written"


def test_ocr_copy_is_the_text_source(tmp_path, fake_text):
    texts, calls = fake_text
    texts["scan.ocr.pdf"] = "recovered text"
    pdf = blank_pdf(tmp_path / "scan.pdf")
    blank_pdf(tmp_path / "scan.ocr.pdf")
    result = S.write_sidecar(pdf)
    assert calls == ["scan.ocr.pdf"]
    assert (tmp_path / "scan.txt").read_text() == "recovered text"
    assert result["source"].endswith("scan.ocr.pdf")


def test_no_text_layer_is_empty_not_failed(tmp_path, fake_text):
    texts, _ = fake_text
    texts["scan.pdf"] = "\f\f"
    result = S.write_sidecar(blank_pdf(tmp_path / "scan.pdf"))
    assert result["status"] == "empty" and result["chars"] == 0


def test_unreadable_pdf_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "extract_text", lambda pdf: (None, None))
    result = S.write_sidecar(blank_pdf(tmp_path / "bad.pdf"))
    assert result["status"] == "failed"
    assert not (tmp_path / "bad.txt").exists()


def test_collect_takes_directories_and_skips_ocr_copies(tmp_path):
    blank_pdf(tmp_path / "b.pdf")
    blank_pdf(tmp_path / "a.pdf")
    blank_pdf(tmp_path / "a.ocr.pdf")
    (tmp_path / "notes.txt").write_text("x")
    pdfs, problems = S.collect([str(tmp_path), str(tmp_path / "a.pdf")])
    assert [p.name for p in pdfs] == ["a.pdf", "b.pdf"]
    assert problems == []
    _, problems = S.collect([str(tmp_path / "missing.pdf")])
    assert problems


def test_page_grep_reads_the_sidecar_this_writes(tmp_path, fake_text):
    texts, _ = fake_text
    texts["order.pdf"] = "first page\fthe written stipulation"
    pdf = blank_pdf(tmp_path / "order.pdf")
    S.write_sidecar(pdf)
    assert pdf_page_grep._from_sidecar(pdf) == "first page\fthe written stipulation"


def test_cli_end_to_end_with_real_extraction(tmp_path):
    blank_pdf(tmp_path / "one.pdf", pages=1)
    proc = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path), "--json"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    (result,) = json.loads(proc.stdout)["results"]
    assert result["status"] == "empty"            # a blank page has no text
    assert (tmp_path / "one.txt").exists()
    again = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path)],
                           capture_output=True, text=True)
    assert again.stdout.startswith("kept")


def test_cli_missing_path_is_status_2(tmp_path):
    proc = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path / "nope.pdf")],
                          capture_output=True, text=True)
    assert proc.returncode == 2
