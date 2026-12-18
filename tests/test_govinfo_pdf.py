"""govinfo_pdf.py: link parsing, page arithmetic, section pins, build().

No network: resolve() and fetch() are stubbed. The page arithmetic matches
what govinfo's link service returned on 2026-12-18:
  /link/statute/124/119 -> STATUTE-124-Pg119.pdf#page=1
  /link/statute/124/242 -> STATUTE-124-Pg119.pdf#page=124
  /link/statute/30/565  -> STATUTE-30-Pg544.pdf#page=22 (a 23-page chunk)
  /link/fr/44/62713     -> FR-1979-10-31.pdf#page=1 (whole issue)
"""

import govinfo_pdf as g

STAT = "https://www.govinfo.gov/link/statute/124/119?link-type=pdf"
PLAW = "https://www.govinfo.gov/link/plaw/111/public/148?link-type=html"
FR = "https://www.govinfo.gov/link/fr/81/31376?link-type=pdf"
CONTENT = "https://www.govinfo.gov/content/pkg"


def test_pdf_link_and_kind():
    assert g.pdf_link(PLAW) == ("https://www.govinfo.gov/link/plaw/111/public/"
                                "148?link-type=pdf")
    assert g.pdf_link(STAT) == STAT
    assert g.link_kind(FR) == "fr"
    # The U.S. Code link is govinfo too, but not a form this module pages.
    assert g.link_kind("https://www.govinfo.gov/link/uscode/42/1983"
                       "?link-type=html") is None
    assert g.pdf_link("https://www.ecfr.gov/current/title-28") is None
    assert g.pdf_link(None) is None


def test_first_page_and_pin_parsing():
    assert g.first_page(STAT) == 119
    assert g.first_page(FR) == 31376
    assert g.first_page(PLAW) is None
    assert g.parse_page("at 31,380") == 31380
    assert g.parse_page("242-45") == 242
    assert g.parse_page(None) is None
    assert g.parse_section("§ 1501(b)") == "1501"
    assert g.parse_section("at 242") is None


def test_pdf_page_arithmetic():
    doc = g.GovDoc(kind="statute", source_url=f"{CONTENT}/x.pdf", start=22,
                   first_page=565, n_pages=23)
    # A cite to 30 Stat. 565 resolves to page 22 of the Pg544 chunk.
    assert doc.pdf_page(565) == 22
    assert doc.pdf_page(566) == 23
    assert doc.pdf_page(544) == 1
    assert doc.pdf_page(567) is None       # past the chunk
    assert doc.pdf_page(543) is None       # before it
    assert doc.last_page == 566
    assert doc.url_at(22).endswith("x.pdf#page=22")
    assert doc.url_at(1).endswith("x.pdf")


def test_whole_issue_never_pages():
    doc = g.GovDoc(kind="fr", source_url=f"{CONTENT}/FR-1979-10-31.pdf",
                   start=1, first_page=62713, whole_issue=True)
    assert doc.pdf_page(62734) is None


def test_section_page_skips_the_table_of_contents():
    doc = g.GovDoc(kind="plaw", source_url="u", start=1, page_texts=[
        "TABLE OF CONTENTS\nSec. 1501. Requirement to maintain coverage.",
        "SEC. 1001. AMENDMENTS TO THE PUBLIC HEALTH SERVICE ACT.",
        "text\nSEC. 1501. REQUIREMENT TO MAINTAIN MINIMUM ESSENTIAL COV-",
        "SEC. 15011. NOT THIS ONE.",
    ])
    assert doc.section_page("1501") == 3
    assert doc.section_page("1001") == 2
    assert doc.section_page("9999") is None


def test_build_downloads_and_reads_page_count(tmp_path, monkeypatch):
    pdf = tmp_path / "STATUTE-124-Pg119.pdf"
    import pymupdf
    d = pymupdf.open()
    for _ in range(3):
        d.new_page()
    d.save(pdf)
    monkeypatch.setattr(g, "resolve", lambda link, timeout=30: (
        f"{CONTENT}/STATUTE-124/pdf/STATUTE-124-Pg119.pdf", 1))
    monkeypatch.setattr(g, "fetch", lambda url, cache_dir=None: pdf)
    doc = g.build(STAT)
    assert doc.pdf == pdf and doc.n_pages == 3 and doc.first_page == 119
    assert doc.pdf_page(121) == 3 and doc.pdf_page(122) is None


def test_build_whole_issue_is_never_downloaded(monkeypatch):
    monkeypatch.setattr(g, "resolve", lambda link, timeout=30: (
        f"{CONTENT}/FR-1979-10-31/pdf/FR-1979-10-31.pdf", 1))

    def no_fetch(*a, **k):
        raise AssertionError("whole issues are not downloaded")
    monkeypatch.setattr(g, "fetch", no_fetch)
    doc = g.build("https://www.govinfo.gov/link/fr/44/62713?link-type=pdf")
    assert doc.whole_issue and doc.pdf is None


def test_build_link_only_skips_download(monkeypatch):
    monkeypatch.setattr(g, "resolve", lambda link, timeout=30: ("u.pdf", 5))
    monkeypatch.setattr(g, "fetch", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("link-only builds do not download")))
    doc = g.build(FR, download=False)
    assert doc.start == 5 and doc.pdf is None


def test_build_degrades_when_govinfo_has_nothing(monkeypatch):
    monkeypatch.setattr(g, "resolve", lambda link, timeout=30: None)
    assert g.build(STAT) is None
    assert g.build("https://example.com/x.pdf") is None


# ── Pass 3B CLI pieces ───────────────────────────────────────────


def test_cite_link_forms():
    base = "https://www.govinfo.gov/link"
    assert g.cite_link("124 Stat. 119") == f"{base}/statute/124/119?link-type=pdf"
    assert g.cite_link("81 Fed. Reg. 31,376") == f"{base}/fr/81/31376?link-type=pdf"
    assert g.cite_link("81 FR 31376") == f"{base}/fr/81/31376?link-type=pdf"
    assert g.cite_link("Pub. L. No. 111-148") == \
        f"{base}/plaw/111/public/148?link-type=pdf"
    assert g.cite_link("Priv. L. No. 104-1") == \
        f"{base}/plaw/104/private/1?link-type=pdf"
    assert g.cite_link("584 U.S. 414") is None


def _plaw(pages):
    return g.GovDoc(kind="plaw", source_url="u", start=1, n_pages=len(pages),
                    page_texts=pages)


def test_quoted_heading_is_amendment_text_not_a_section():
    # GPO opens quotations with two left single quotes: the ACA's § 1501
    # inserts IRC "SEC. 5000A." and runs on past it to SEC. 1502.
    doc = _plaw(["Sec. 1501. contents",
                 "SEC. 1501. REQUIREMENT.\n(a) Findings.",
                 "‘‘SEC. 5000A. REQUIREMENT TO MAINTAIN COVERAGE.",
                 "end of 1501.\nSEC. 1502. REPORTING.",
                 "‘‘SEC. 1501. QUOTED, NOT THE HEADING."])
    text, first, last = doc.section_text("1501")
    assert (first, last) == (2, 4)
    assert "5000A" in text and "end of 1501." in text
    assert "1502" not in text
    assert doc.section_page("5000A") is None


def test_find_quote_labels_printed_pages_and_page_breaks():
    doc = g.GovDoc(kind="statute", source_url="u", start=1, first_page=242,
                   n_pages=2, page_texts=[
                       "an applicable individual shall for each month be-\n",
                       "ginning after 2013 ensure that the individual is"])
    runs = g.find_quote(doc, "shall for each month beginning after 2013 ensure")
    assert runs == [{"segment": "shall for each month beginning after 2013 ensure",
                     "pages": ["242-243"]}]
    assert g.find_quote(doc, "applicable individual shall")[0]["pages"] == ["242"]
    plaw = _plaw(["x", "applicable individual shall"])
    assert g.find_quote(plaw, "applicable individual shall")[0]["pages"] == \
        ["PDF p. 2"]


def test_cli_prints_pages_and_flags_a_pin_outside(monkeypatch, capsys):
    doc = g.GovDoc(kind="statute", source_url="u.pdf", start=1, first_page=119,
                   n_pages=2, page_texts=["124 STAT. 119 text", "124 STAT. 120"])
    monkeypatch.setattr(g, "build", lambda link, cache_dir=None: doc)
    assert g.main(["124 Stat. 119", "--pages", "120,500"]) == 0
    out = capsys.readouterr().out
    assert "=== 124 Stat. 120 (PDF page 2 of 2) ===" in out
    assert "=== 124 Stat. 500: NOT IN THIS DOCUMENT (pp. 119-120) ===" in out


def test_cli_refuses_whole_issue_and_early_public_laws(monkeypatch, capsys):
    monkeypatch.setattr(g, "build", lambda link, cache_dir=None: g.GovDoc(
        kind="fr", source_url="FR-1979-10-31.pdf", start=1, first_page=62713,
        whole_issue=True))
    assert g.main(["44 Fed. Reg. 62,713"]) == 1
    assert "unconfirmed" in capsys.readouterr().err
    assert g.main(["Pub. L. No. 94-142"]) == 1
    assert "104th Congress" in capsys.readouterr().err
