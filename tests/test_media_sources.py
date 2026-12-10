"""Transcript and recording sources in the citation review page.

A fact checked against a recording (a body-camera video, a 911 call) has a
transcript behind it, not a PDF. Before 4.34.0 a ``file`` hint naming a
.txt transcript was handed to the PDF.js viewer, which showed "Invalid PDF
structure" for every such source. These tests pin the guard, the resolver's
new paths, the transcript parsers, and the transcript/media viewer.
"""

import json
import re
import shutil
import subprocess

import pytest
from pypdf import PdfWriter

import media_sources as ms
from cite_review import (
    _UNSUPPORTED_WARNED,
    _build_html,
    _generate_local_pdf_viewers,
    _resolve_fact_source,
    _source_href,
    _split_paragraphs,
)


def _write_pdf(path):
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    with open(path, "wb") as fh:
        w.write(fh)


VTT = """WEBVTT

NOTE
MACHINE TRANSCRIPT. NOT CHECKED BY EAR.

00:00:04.880 --> 00:00:05.600
Thank you.

00:03:45.820 --> 00:03:49.000
<v Officer>The dog ran out, like, past me &amp; the dog</v>

1:02:03.500 --> 1:02:05.000
Past the hour.
"""

SRT = """1
00:00:01,500 --> 00:00:03,000
First line

2
00:01:00,000 --> 00:01:02,250
Second
line
"""


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------

class TestTimes:
    @pytest.mark.parametrize("ts,want", [
        ("0:04:10", 250.0), ("04:10", 250.0), ("00:29.9", 29.9),
        ("1:02:03.5", 3723.5), ("00:00:30,500", 30.5)])
    def test_parse_seconds(self, ts, want):
        assert ms.parse_seconds(ts) == pytest.approx(want)

    def test_source_time_from_raw(self):
        assert ms.source_time(
            {"raw": "R76 at 0:04:10 (machine transcript)"}) == 250

    def test_source_time_prefers_the_file_time_over_a_clock(self):
        assert ms.source_time(
            {"raw": "14:05:33.0 (file 4:25.0)"}) == pytest.approx(265.0)

    def test_time_key_wins(self):
        assert ms.source_time({"time": "0:01:00", "raw": "R76 at 0:04:10"}) == 60
        assert ms.source_time({"time": 12.5}) == 12.5

    def test_no_time(self):
        assert ms.source_time({"raw": "R243, p. 6"}) is None

    def test_source_item(self):
        assert ms.source_item({"item": "R76"}) == "R76"
        assert ms.source_item({"item": "", "raw": "R. 75 at 1:00"}) == "R75"
        assert ms.source_item({"item": "017"}) is None


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

class TestParsers:
    def test_vtt(self):
        rows = ms.parse_cues(VTT)
        timed = [r for r in rows if r["t"] is not None]
        assert [r["t"] for r in timed] == pytest.approx([4.88, 225.82, 3723.5])
        assert timed[1]["text"] == "Officer: The dog ran out, like, past me & the dog"
        notes = [r["text"] for r in rows if r["t"] is None]
        assert "MACHINE TRANSCRIPT. NOT CHECKED BY EAR." in notes

    def test_srt(self):
        rows = ms.parse_cues(SRT)
        assert [r["t"] for r in rows] == pytest.approx([1.5, 60.0])
        assert rows[1]["text"] == "Second line"

    def test_text_layouts(self):
        text = "\n".join([
            "State v. Doe header line",
            "14:02:10  R76  0:00:50  Synced line.",
            "14:05:33.0 (file 4:25.0)  Cross-check line.",
            "[16:49.3] Bracketed line.",
            "0:00:30  14:02:03  Per-camera line.",
            "file time  clock     text",
        ])
        rows = ms.parse_text_lines(text)
        assert rows[0] == {"t": None, "item": None,
                           "text": "State v. Doe header line"}
        assert rows[1] == {"t": 50.0, "item": "R76", "text": "Synced line."}
        assert rows[2]["t"] == pytest.approx(265.0)
        assert rows[2]["text"] == "Cross-check line."
        assert rows[3]["t"] == pytest.approx(1009.3)
        assert rows[4] == {"t": 30.0, "item": None, "text": "Per-camera line."}
        assert rows[5]["t"] is None

    def test_cp1252_transcript_reads(self, tmp_path):
        p = tmp_path / "t.txt"
        p.write_bytes("[00:01.0] It’s here.".encode("cp1252"))
        assert ms.parse_transcript(p)[0]["text"] == "It’s here."


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

@pytest.fixture
def case(tmp_path):
    rec = tmp_path / "record"
    rec.mkdir()
    _write_pdf(rec / "R74 - Order.pdf")
    (rec / "R74 - Order.txt").write_text("ORDER", encoding="utf-8")
    (rec / "R75_Smith_BWC.mp4").write_bytes(b"\x00\x00\x00 ftypisom")
    (rec / "R75_Smith_BWC.vtt").write_text(VTT, encoding="utf-8")
    (rec / "R76 - Jones BWC.mp4").write_bytes(b"\x00\x00\x00 ftypisom")
    (rec / "R77 - Call.vtt").write_text(VTT, encoding="utf-8")
    (tmp_path / "doe_R75-R76_synced.txt").write_text(
        "14:02:10  R76  0:00:50  Whose car is that?\n",
        encoding="utf-8")
    (tmp_path / "notes.docx").write_bytes(b"PK\x03\x04")
    return tmp_path, rec


class TestResolve:
    def test_txt_hint_without_a_pdf_is_a_transcript(self, case):
        base, rec = case
        got = _resolve_fact_source(
            {"item": "R76", "file": "doe_R75-R76_synced.txt"}, rec, [], base)
        assert got.name == "doe_R75-R76_synced.txt"
        assert ms.source_kind(got) == "transcript"

    def test_txt_hint_that_is_a_pdf_sidecar_means_the_pdf(self, case):
        base, rec = case
        got = _resolve_fact_source(
            {"item": "R74", "file": "record/R74 - Order.txt"}, rec, [], base)
        assert got.name == "R74 - Order.pdf"

    def test_unsupported_hint_warns_and_falls_through(self, case, capsys):
        base, rec = case
        _UNSUPPORTED_WARNED.clear()
        got = _resolve_fact_source(
            {"item": "R74", "file": "notes.docx"}, rec, [], base)
        assert got.name == "R74 - Order.pdf"   # fell through to the item
        assert "notes.docx is neither a PDF" in capsys.readouterr().err

    def test_record_item_recording_resolves_to_its_vtt(self, case):
        base, rec = case
        got = _resolve_fact_source({"item": "R75"}, rec, [], base)
        assert got.name == "R75_Smith_BWC.vtt"

    def test_record_item_recording_without_transcript(self, case):
        base, rec = case
        got = _resolve_fact_source({"item": "R76"}, rec, [], base)
        assert got.name == "R76 - Jones BWC.mp4"
        assert ms.source_kind(got) == "media"

    def test_record_item_cue_file_alone(self, case):
        base, rec = case
        got = _resolve_fact_source({"item": "R77"}, rec, [], base)
        assert got.name == "R77 - Call.vtt"

    def test_item_boundary_holds(self, case):
        base, rec = case
        assert _resolve_fact_source({"item": "R7"}, rec, [], base) is None


# ---------------------------------------------------------------------------
# Viewers
# ---------------------------------------------------------------------------

class TestPdfGuard:
    def test_non_pdf_never_reaches_pdfjs(self, tmp_path, capsys):
        txt = tmp_path / "transcript.txt"
        txt.write_text("[00:01.0] hello", encoding="utf-8")
        got = _generate_local_pdf_viewers([txt], tmp_path / "review.html")
        assert got == {}
        assert not (tmp_path / "review_pdfs").exists()
        assert "transcript.txt is not a PDF" in capsys.readouterr().err


class TestAvViewers:
    def _payload(self, html_str):
        m = re.search(r"var DATA = (.*?);\nvar hp", html_str, re.S)
        return json.loads(m.group(1))

    def test_transcript_viewer_links_both_recordings(self, case, capsys):
        base, rec = case
        out = base / "out" / "review.html"
        out.parent.mkdir()
        key = str((base / "doe_R75-R76_synced.txt").resolve())
        got = ms.generate_av_viewers({key: {"R76"}}, out,
                                     search_dirs=[rec, base])
        assert got[key] == "review_pdfs/doe_R75-R76_synced.html"
        data = self._payload(
            (out.parent / got[key]).read_text(encoding="utf-8"))
        assert set(data["media"]) == {"R75", "R76"}
        # Relative to the viewer's own folder, spaces percent-encoded.
        assert data["media"]["R76"]["url"] == \
            "../../record/R76%20-%20Jones%20BWC.mp4"
        assert data["rows"][0]["item"] == "R76"
        assert "recording(s) linked" in capsys.readouterr().err

    def test_vtt_beside_recording_defaults_to_it(self, case):
        base, rec = case
        out = base / "review.html"
        key = str((rec / "R75_Smith_BWC.vtt").resolve())
        got = ms.generate_av_viewers({key: {"R75"}}, out, search_dirs=[rec])
        data = self._payload((base / got[key]).read_text(encoding="utf-8"))
        assert data["default"] == "R75"
        assert data["machine"] is False
        assert data["media"]["R75"]["kind"] == "video"

    def test_script_close_in_transcript_cannot_break_out(self, tmp_path):
        t = tmp_path / "x.txt"
        t.write_text("[00:01.0] </script><b>x</b>", encoding="utf-8")
        out = tmp_path / "review.html"
        got = ms.generate_av_viewers({str(t.resolve()): set()}, out)
        page = (tmp_path / got[str(t.resolve())]).read_text(encoding="utf-8")
        assert page.count("</script>") == 1

    def test_source_href_uses_the_av_hash(self):
        s = {"_resolved_path": "/a/t.vtt", "_kind": "transcript",
             "item": "R76", "raw": "R76 at 0:04:10", "quote": "not my car"}
        href = _source_href(s, {"/a/t.vtt": "review_pdfs/t.html"}, False)
        assert href == ("review_pdfs/t.html#hl=not%20my%20car"
                        "&t=250&item=R76")

    def test_page_marks_the_source_kind(self):
        text = "Para one.\n\n[¶2] He said no."
        facts = [{"para": "2", "claim": "c", "draft_quote": "He said no.",
                  "result": "verified", "result_label": "Verified",
                  "note": "", "sources": [
                      {"raw": "R76 at 0:04:10", "item": "R76",
                       "_resolved_path": "/a/t.vtt", "_kind": "transcript"}]}]
        html_str = _build_html("t", [], _split_paragraphs(text), "k", text,
                               facts=facts,
                               fact_viewers={"/a/t.vtt": "review_pdfs/t.html"})
        assert '"kind": "transcript"' in html_str or \
            '"kind":"transcript"' in html_str

    def test_viewer_script_parses(self, tmp_path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not on PATH")
        page = ms.viewer_html(json.dumps(
            {"title": "t", "rows": [], "media": {}, "default": None,
             "machine": True}), "t")
        js = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
        f = tmp_path / "viewer.js"
        f.write_text(js, encoding="utf-8")
        r = subprocess.run([node, "--check", str(f)], capture_output=True,
                           text=True)
        assert r.returncode == 0, r.stderr
