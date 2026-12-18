"""Tests for usreports_pdf.py -- official U.S. Reports pages for one case.

The fixtures are synthetic PDFs laid out like the real sources: a bound
volume (front matter, page labels, running heads, an unnumbered plate that
throws the labels off, a misprinted running cite, the next case, a
Reporter's Note) and a Library of Congress per-case scan. The cache is
pre-filled, so nothing touches the network.
"""

import pytest

pymupdf = pytest.importorskip("pymupdf")

import usreports_pdf as U  # noqa: E402

VOL = 584
BV_URL = f"https://www.supremecourt.gov/opinions/boundvolumes/{VOL}bv.pdf"


def _page(doc, head, body=""):
    pg = doc.new_page(width=432, height=648)
    pg.insert_text((36, 40), head, fontsize=9)
    if body:
        pg.insert_text((36, 80), body, fontsize=9)


def _bound_volume(path):
    """Front matter, case at 10 (pp. 10-16, with a plate after 12), case at
    17 (pp. 17-18), then the Reporter's Note."""
    doc = pymupdf.open()
    for t in ("UNITED STATES REPORTS", "CONTENTS", "TABLE OF CASES"):
        _page(doc, t)
    _page(doc, "10 OCTOBER TERM, 2017", "Syllabus ALPHA v. BETA")
    _page(doc, f"Cite as: {VOL} U. S. 10 (2018) 11 Opinion of the Court",
          "Justice Ginsburg delivered the opinion of the Court.")
    _page(doc, "12 ALPHA v. BETA Opinion of the Court",
          "The question presented is whether counsel may concede guilt.")
    _page(doc, "APPENDIX TO OPINION OF THE COURT", "Fig. 1")   # plate
    _page(doc, f"Cite as: {VOL} U. S. 10 (2018) 13 Opinion of the Court",
          "Such an admission blocks the defendant's right.")
    _page(doc, "14 ALPHA v. BETA Thomas, J., dissenting", "I respectfully")
    # Misprinted running cite: the official print has these.
    _page(doc, f"Cite as: {VOL} U. S. 1 (2018) 15 Thomas, J., dissenting",
          "dissent.")
    _page(doc, "16 ALPHA v. BETA Thomas, J., dissenting", "The end.")
    _page(doc, "OCTOBER TERM, 2017 17", "Syllabus GAMMA v. DELTA")
    _page(doc, f"Cite as: {VOL} U. S. 17 (2018) 18 Per Curiam", "Reversed.")
    _page(doc, "Reporter's Note The next page is purposely numbered 901.")
    # Labels count the plate, as the real volumes do: from the plate on,
    # label = printed number + 1.
    doc.set_page_labels([
        {"startpage": 0, "prefix": "", "style": "r", "firstpagenum": 1},
        {"startpage": 3, "prefix": "", "style": "D", "firstpagenum": 10},
    ])
    doc.save(path)
    doc.close()


@pytest.fixture
def bv_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    _bound_volume(cache / f"{VOL}bv.pdf")
    return cache


@pytest.fixture
def loc_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    doc = pymupdf.open()
    for k in range(3):
        _page(doc, "STRICKLAND v. WASHINGTON", f"scan page {k + 1}")
    doc.save(cache / "usrep466668.pdf")
    doc.close()
    return cache


# --- parsing and URLs --------------------------------------------------------


def test_parse_us_cite():
    assert U.parse_us_cite("584 U.S. 414") == (584, 414)
    assert U.parse_us_cite("584 U. S. 414, 420") == (584, 414)
    assert U.parse_us_cite("2024 ND 42") is None


def test_official_url_matches_jetcite_coverage():
    assert "tile.loc.gov" in U.official_pdf_url(466, 668)
    assert U.official_pdf_url(584, 414) == BV_URL
    assert U.official_pdf_url(590, 1) is None


def test_parse_pages_ranges_and_shorthand():
    assert U._parse_pages("417, 420-422") == [417, 420, 421, 422]
    assert U._parse_pages("420-22") == [420, 421, 422]


# --- bound volume ------------------------------------------------------------


def test_extract_finds_case_despite_label_drift(bv_cache, tmp_path):
    ex = U.build_extract(VOL, 10, tmp_path / "a.pdf", url=BV_URL,
                         cache_dir=bv_cache)
    assert ex is not None
    # Pages 10-16 printed, plus the unnumbered plate: 8 PDF pages.
    assert (ex.first_page, ex.last_page, ex.n_pages) == (10, 16, 8)
    assert ex.source_start == 4
    assert pymupdf.open(ex.pdf).page_count == 8
    # Printed numbers, not labels: page 13 follows the plate.
    assert ex.extract_page(12) == 3
    assert ex.extract_page(13) == 5
    assert ex.source_url_at(13) == BV_URL + "#page=8"


def test_misprinted_running_cite_does_not_end_the_case(bv_cache, tmp_path):
    ex = U.build_extract(VOL, 10, tmp_path / "a.pdf", url=BV_URL,
                         cache_dir=bv_cache)
    assert ex.extract_page(15) == 7
    assert ex.extract_page(16) == 8


def test_next_case_found_where_its_label_is_wrong(bv_cache, tmp_path):
    # Label "17" sits on case 10's last page; the case at 17 is one later.
    ex = U.build_extract(VOL, 17, tmp_path / "b.pdf", url=BV_URL,
                         cache_dir=bv_cache)
    assert (ex.first_page, ex.last_page, ex.n_pages) == (17, 18, 2)
    assert ex.source_start == 12


def test_page_outside_the_case(bv_cache, tmp_path):
    ex = U.build_extract(VOL, 10, tmp_path / "a.pdf", url=BV_URL,
                         cache_dir=bv_cache)
    assert not ex.contains(17)
    assert ex.extract_page(17) is None
    assert ex.source_url_at(17) == BV_URL
    assert ex.source_url_at(None) == BV_URL


def test_unknown_first_page_is_none(bv_cache, tmp_path):
    assert U.build_extract(VOL, 11, tmp_path / "x.pdf", url=BV_URL,
                           cache_dir=bv_cache) is None


def test_page_texts_keyed_by_printed_page(bv_cache, tmp_path):
    ex = U.build_extract(VOL, 10, tmp_path / "a.pdf", url=BV_URL,
                         cache_dir=bv_cache)
    assert "admission blocks" in ex.page_texts[13]
    assert "Fig. 1" not in " ".join(ex.page_texts.values())


# --- LOC scan ----------------------------------------------------------------


def test_loc_scan_maps_by_position(loc_cache, tmp_path):
    ex = U.build_extract(466, 668, tmp_path / "s.pdf", cache_dir=loc_cache)
    assert (ex.first_page, ex.last_page, ex.source_start) == (668, 670, 1)
    assert ex.extract_page(669) == 2
    assert ex.source_url_at(670).endswith("usrep466668.pdf#page=3")
    assert ex.source_url_at(668).endswith("usrep466668.pdf")


# --- interpolation -----------------------------------------------------------


def test_unheaded_numbered_page_is_interpolated():
    ex = U.CaseExtract(volume=581, first_page=285, last_page=290, pdf=None,
                       source_url="u", source_start=1, n_pages=6,
                       page_map={285: 1, 286: 2, 288: 4, 289: 5, 290: 6})
    assert ex.extract_page(287) == 3


def test_interpolation_never_runs_into_the_next_read_page():
    # 286 and 287 missing, but only one page between 285 and 288: a plate
    # stands where a number would be, so neither can be placed.
    ex = U.CaseExtract(volume=1, first_page=285, last_page=288, pdf=None,
                       source_url="u", source_start=1, n_pages=3,
                       page_map={285: 1, 288: 3})
    assert ex.extract_page(286) == 2
    assert ex.extract_page(287) is None


# --- fetch -------------------------------------------------------------------


def test_fetch_uses_cache_without_network(bv_cache, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(U.urllib.request, "urlopen", boom)
    assert U.fetch(BV_URL, bv_cache) == bv_cache / f"{VOL}bv.pdf"


def test_fetch_rejects_non_pdf(tmp_path):
    page = tmp_path / "page.html"
    page.write_text("<html>blocked</html>")
    cache = tmp_path / "cache"
    assert U.fetch(page.as_uri(), cache) is None
    assert not list(cache.glob("*.pdf"))


def test_fetch_failure_degrades(tmp_path, capsys):
    assert U.fetch((tmp_path / "missing.pdf").as_uri(), tmp_path / "c") is None
    assert "could not download" in capsys.readouterr().err


# --- quotation matching ------------------------------------------------------


def test_fold_undoes_print_artifacts():
    official = "the funda­mental choices about his own de-  fense; frst confict"
    assert U.fold("the fundamental choices about his own defense") in \
        U.fold(official)
    assert U.fold("first conflict") in U.fold(official)
    assert U.fold("self-incrimination") == U.fold("self- incrimination")
    assert U.fold("“defendant’s”") == U.fold('"defendant\'s"')


def test_quote_segments_split_at_alterations():
    segs = U.quote_segments(
        "[s]uch an admission blocks the defendant’s right")
    assert segs == ["an admission blocks the defendant’s right"]
    segs = U.quote_segments(
        "contemplat[es] a norm in which the accused . . . is master of his "
        "own defense")
    assert segs == ["is master of his own defense", "a norm in which the accused"]
    assert U.quote_segments("lawyer’s province") == []
    assert U.quote_segments("lawyer’s province", min_words=2) == \
        ["lawyer’s province"]


def test_find_quote_reports_pages_and_page_breaks():
    ex = U.CaseExtract(volume=1, first_page=10, last_page=11, pdf=None,
                       source_url="u", source_start=1, n_pages=2,
                       page_map={10: 1, 11: 2},
                       page_texts={10: "alpha beta gamma delta",
                                   11: "epsilon zeta eta"})
    assert U.find_quote(ex, "beta gamma delta")[0]["pages"] == ["10"]
    assert U.find_quote(ex, "gamma delta epsilon")[0]["pages"] == ["10-11"]
    assert U.find_quote(ex, "theta iota kappa")[0]["pages"] == []


# --- CLI ---------------------------------------------------------------------


def test_cli_prints_requested_pages(bv_cache, capsys):
    rc = U.main([f"{VOL} U.S. 10", "--pages", "13,17", "--cache-dir",
                 str(bv_cache), "--find", "[s]uch an admission blocks the "
                 "defendant's right"])
    out = capsys.readouterr().out
    assert rc == 0
    assert f"{VOL} U.S. 10: pages 10-16" in out
    assert "13: an admission blocks" in out
    assert f"=== {VOL} U.S. 13 (extract page 5 of 8) ===" in out
    assert "NOT IN THIS CASE" in out


def test_cli_volume_without_official_pdf(capsys):
    assert U.main(["590 U.S. 1"]) == 1
    assert "slip opinion" in capsys.readouterr().err


def test_word_soft_hyphenated_across_a_page_break_rejoins():
    # The bound volumes break a word with a soft hyphen; when the break
    # falls at the foot of a page, the word finishes on the next page.
    # clean_text used to drop that hyphen, leaving "de" + "fense".
    assert U.clean_text("the right to de­\n") == "the right to de-"
    assert U.clean_text("de­fense mid-page") == "defense mid-page"
    ex = U.CaseExtract(volume=VOL, first_page=10, last_page=11, pdf=None,
                       source_url=BV_URL, source_start=1, n_pages=2,
                       page_map={10: 1, 11: 2},
                       page_texts={10: U.clean_text("the right to de­\n"),
                                   11: U.clean_text("fense counsel matters")})
    runs = U.find_quote(ex, "the right to defense counsel")
    assert runs == [{"segment": "the right to defense counsel",
                     "pages": ["10-11"]}]
