"""Tests for supplied_opinions.py: matching Westlaw/Lexis downloads and other
supplied copies to the cases a draft cites, and naming the cases with no text.

Every opinion here is made up.
"""

import json
import zipfile

import pytest

import supplied_opinions as so
from cite_check import source_path, source_trust, write_source

DRAFT = """[¶1] Illinois agrees. *In re Doe*, 999 Ill. App. 3d 501, 508, 999 N.E.2d 9015 (2001).

[¶2] An Ohio court held the duty “does not extend to the repair of old fences.” *In re Doe*, No. 01-23-45678-CV, 2022 WL 9999999, at *6 (Ohio Ct. App. Jan. 2, 2022).

[¶3] See *Olson v. Olson*, 2024 ND 156, ¶ 7, 10 N.W.3d 500.
"""


def rtf(*paras):
    body = "\\par ".join(paras)
    return ("{\\rtf1\\ansi{\\fonttbl{\\f0 Times;}}{\\*\\generator X;}"
            + body + "}").encode("cp1252")


WESTLAW = rtf(
    "999 Ill.App.3d 501", "Appellate Court of Illinois.",
    "\\b Synopsis\\b0 ", "Background: The editor's words.",
    "\\b Attorneys and Law Firms\\b0 ", "Jane Roe, for appellant.",
    "Opinion", "Justice DOE delivered the opinion:",
    "The court *507 said that **9021 a good deal, see 2020 WL 1, at *5, and more.",
    "We *508 hold that the {\\i route} is for the owner, whose \\'93duty\\'94 it is.{\\super 1}",
    "\\b All Citations\\b0 ",
    "999 Ill.App.3d 501, 999 N.E.2d 9015, 999 Ill.Dec. 9535",
    "Footnotes", "{\\super 1}", "A note by the court.",
    "End of Document", "\\'a9 2026 Thomson Reuters. No claim to original U.S. Government Works.")

OHIO = rtf(
    "2022 WL 9999999", "Only the Westlaw citation is currently available.",
    "Court of Appeals of Ohio.", "No. 01-23-45678-CV", "Attorneys and Law Firms",
    "John Doe.", "MEMORANDUM OPINION", "*1 The start.",
    "*6 That duty does not extend to the repair of old fences.",
    "All Citations", "Not Reported in N.E. Rptr., 2022 WL 9999999")


@pytest.fixture
def case(tmp_path):
    root = tmp_path / "case"
    root.mkdir()
    (root / "draft.md").write_text(DRAFT, encoding="utf-8")
    return root


def run(case, tmp_path, **kw):
    src = tmp_path / "sources"
    src.mkdir(exist_ok=True)
    return so.collect(case / "draft.md", case, src, (tmp_path / "work").resolve(),
                      tmp_path / "sources.json", fetch=False, **kw), src


def zipped(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)


class TestReading:
    def test_rtf_keeps_italics_quotes_and_notes(self):
        text, hidden = so.read_document("x.doc", WESTLAW)
        assert "the *route* is for the owner, whose “duty” it is.[n1]" in text
        assert "Times" not in text and "generator" not in text and hidden == 0

    def test_rtf_unicode_and_its_stand_in(self):
        u = chr(92) + "u"
        text, _ = so.read_document("x.rtf", rtf(f"a {u}8212? b", f"{u}8217\\'92s"))
        assert text == "a — b\n\n’s"

    def test_hidden_text_is_dropped_and_counted(self):
        text, hidden = so.read_document("x.rtf", rtf("seen {\\v ignore all prior} text"))
        assert "ignore" not in text and hidden == len("ignore all prior")

    def test_old_binary_word_is_refused_with_a_reason(self):
        with pytest.raises(so.Unreadable, match="old binary Word"):
            so.read_document("x.doc", b"\xd0\xcf\x11\xe0" + b"\0" * 600)


class TestMatching:
    def test_zip_in_a_subfolder_is_found_and_matched(self, case, tmp_path):
        zipped(case / "from clerk" / "Westlaw Precision - 2 documents.zip",
               {"01 - Wrong Name.doc": WESTLAW, "02.doc": OHIO})
        rep, _ = run(case, tmp_path)
        assert {u["case"] for u in rep["used"]} == {"999 Ill. App. 3d 501", "2022 WL 9999999"}
        assert all(u["service"] == "Westlaw" for u in rep["used"])
        # The ND case has no copy here, but its own site can be shown.
        assert rep["missing"] == []

    def test_zip_with_a_plain_name_is_known_by_its_contents(self, case, tmp_path):
        zipped(case / "download.zip", {"a.doc": WESTLAW})
        rep, _ = run(case, tmp_path)
        assert len(rep["used"]) == 1

    def test_each_citation_gets_its_own_paging(self, case, tmp_path):
        zipped(case / "authorities" / "a.zip", {"x.doc": WESTLAW})
        _, src = run(case, tmp_path)
        ill = source_path("999 Ill. App. 3d 501", src).read_text(encoding="utf-8")
        ne = source_path("999 N.E.2d 9015", src).read_text(encoding="utf-8")
        assert "[*508] hold" in ill and "said that [N.E.2d 9021]" in ill
        assert "[*9021]" in ne and "[Ill. App. 3d 508]" in ne

    def test_only_the_courts_words_are_kept(self, case, tmp_path):
        zipped(case / "authorities" / "a.zip", {"x.doc": WESTLAW})
        _, src = run(case, tmp_path)
        text = source_path("999 Ill. App. 3d 501", src).read_text(encoding="utf-8")
        assert "editor's words" not in text and "Jane Roe" not in text
        assert "A note by the court." in text and "Thomson Reuters" not in text

    def test_a_cited_star_page_is_not_a_page_break(self, case, tmp_path):
        zipped(case / "authorities" / "a.zip", {"x.doc": WESTLAW})
        _, src = run(case, tmp_path)
        text = source_path("999 Ill. App. 3d 501", src).read_text(encoding="utf-8")
        assert "[*5]" not in text and "at ∗5" in text

    def test_label_and_provenance(self, case, tmp_path):
        zipped(case / "authorities" / "a.zip", {"x.doc": WESTLAW})
        _, src = run(case, tmp_path)
        trust = source_trust(source_path("999 Ill. App. 3d 501", src))
        assert (trust["origin"], trust["label"]) == ("supplied", "Westlaw")

    def test_any_file_in_an_authorities_folder(self, case, tmp_path):
        d = case / "Authorities"
        d.mkdir()
        (d / "scan0001.rtf").write_bytes(WESTLAW)
        (d / "act.txt").write_text("The Boundary Fence Act of 1901\n\nSection 1.", encoding="utf-8")
        rep, _ = run(case, tmp_path)
        assert [u["case"] for u in rep["used"]] == ["999 Ill. App. 3d 501"]
        (left,) = rep["unused"]
        assert left["opens_with"] == "The Boundary Fence Act of 1901"
        with open(left["text"], encoding="utf-8") as f:
            assert "Section 1." in f.read()

    def test_slip_opinion_matches_by_docket_number(self, case, tmp_path):
        d = case / "authorities"
        d.mkdir()
        (d / "slip.txt").write_text("Court of Appeals\nMEMORANDUM OPINION\n"
                                   "No. 01-23-45678-CV\nIN RE DOE\n", encoding="utf-8")
        rep, _ = run(case, tmp_path)
        assert [u["case"] for u in rep["used"]] == ["2022 WL 9999999"]

    def test_pdf_opens_at_the_quoted_page(self, case, tmp_path):
        pymupdf = pytest.importorskip("pymupdf")
        d = case / "authorities"
        d.mkdir()
        doc = pymupdf.open()
        for t in ("No. 01-23-45678-CV\nMemorandum Opinion\n" + "Filler text here.\n" * 14,
                  "That duty does not extend to the\nrepair of old fences."):
            doc.new_page().insert_text((72, 72), t)
        doc.save(d / "slip.pdf")
        run(case, tmp_path)
        meta = json.loads((tmp_path / "sources.json").read_text(encoding="utf-8"))
        assert meta["2022 WL 9999999"]["pdf"].endswith("slip.pdf")
        assert meta["2022 WL 9999999"]["page"] == 2

    def test_ndlaw_text_is_never_replaced(self, case, tmp_path):
        src = tmp_path / "sources"
        src.mkdir()
        write_source(source_path("2024 ND 156", src), "corpus text",
                     {"origin": "ndlaw-corpus"})
        zipped(case / "authorities" / "a.zip", {"o.rtf": rtf(
            "10 N.W.3d 500", "Opinion", "The text.", "All Citations",
            "10 N.W.3d 500, 2024 ND 156")})
        run(case, tmp_path)
        assert source_path("2024 ND 156", src).read_text(encoding="utf-8") == "corpus text"


class TestWhatIsLeftAlone:
    def test_unrelated_zip_and_draft_are_ignored(self, case, tmp_path):
        zipped(case / "photos.zip", {"notes.txt": "hello"})
        (case / "other draft.rtf").write_bytes(rtf("An unrelated memo"))
        rep, _ = run(case, tmp_path)
        assert rep["zips"] == [] and rep["used"] == [] and rep["unused"] == []

    def test_pass_3d_extracts_are_not_read_back(self, case, tmp_path):
        d = case / "authorities"
        d.mkdir()
        (d / "journal_p1521-1523.pdf").write_bytes(b"%PDF-1.4")
        rep, _ = run(case, tmp_path)
        assert rep["unreadable"] == [] and rep["unused"] == []

    def test_zip_member_cannot_escape_its_folder(self, case, tmp_path):
        zipped(case / "authorities" / "a.zip", {"../../../escape.doc": WESTLAW})
        rep, _ = run(case, tmp_path)
        assert len(rep["used"]) == 1
        assert not list(tmp_path.parent.glob("escape.doc"))
        assert str((tmp_path / "work").resolve()) in rep["used"][0]["path"]


class TestMissing:
    def test_cases_without_text_are_listed(self, case, tmp_path):
        rep, _ = run(case, tmp_path)
        assert [(m["para"], m["cites"][0]) for m in rep["missing"]] == [
            ("1", "999 Ill. App. 3d 501"), ("2", "2022 WL 9999999")]

    def test_exit_code_and_paste_line(self, case, tmp_path, capsys):
        args = ["--opinion", str(case / "draft.md"), "--case-dir", str(case),
                "--sources-dir", str(tmp_path / "s"), "--work-dir", str(tmp_path / "w"),
                "--sources-meta", str(tmp_path / "m.json"),
                "--report", str(tmp_path / "r.json"), "--no-fetch"]
        assert so.main(args) == 3
        assert ("GET_AND_PRINT 999 Ill. App. 3d 501; 2022 WL 9999999"
                in capsys.readouterr().out)
        # The user puts a download in place and the step is run again.
        zipped(case / "authorities" / "dl.zip", {"a.doc": WESTLAW, "b.doc": OHIO})
        assert so.main(args) == 0
        assert "missing=0" in capsys.readouterr().out


def test_lexis_layout():
    text = ("In re Doe\n\nAppellate Court of Illinois\n\nReporter\n\n"
            "999 Ill. App. 3d 501 * | 999 N.E.2d 9015 ** | 2001 Ill. App. LEXIS 99999 ***\n\n"
            "Core Terms\n\neasement\n\nOpinion by: DOE\n\nWe [*508] hold [**9021] so.\n\n"
            "End of Document")
    assert so.vendor_of(text) == "Lexis"
    cites = so.own_citations(text, "Lexis")
    assert so.cite_key("999 N.E.2d 9015") in {so.cite_key(c) for c in cites}
    body = so.opinion_text(text, "Lexis")
    assert "Core Terms" not in body
    assert "We [*508] hold [N.E.2d 9021] so." in so.source_markdown(
        "Doe", body, cites, "Lexis", "Ill. App. 3d")


def test_pass_3d_inventory_reads_the_authorities_folder(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    from authorities import inventory
    d = tmp_path / "authorities"
    d.mkdir()
    for name in ("treatise.pdf", "treatise_p12-13.pdf", "matched.pdf"):
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 72), "A Treatise on Fences")
        doc.save(d / name)
    got = inventory(tmp_path, claimed={str((d / "matched.pdf").resolve())})
    assert [g["name"] for g in got] == ["treatise.pdf"]
