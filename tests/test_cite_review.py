"""Tests for cite_review.py — citation review HTML generator."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cite_review import (
    _IFRAME_OK_DOMAINS,
    _build_html,
    _load_authorities,
    _find_paragraph,
    _ndlaw_eligible,
    _ndlaw_url,
    _assign_short_names,
    _opinion_to_html,
    _split_paragraphs,
    _short_case_name,
    _via_key,
)


# ---------------------------------------------------------------------------
# _split_paragraphs
# ---------------------------------------------------------------------------

class TestSplitParagraphs:
    def test_standard_markers(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        nums = [p["num"] for p in paras]
        assert nums == [1, 2, 3, 4]

    def test_bracketed_markers(self):
        text = "[¶1] First.\n\n[¶2] Second.\n\n[¶3] Third."
        paras = _split_paragraphs(text)
        assert len(paras) == 3
        assert paras[0]["num"] == 1
        assert "First." in paras[0]["text"]

    def test_no_markers(self):
        text = "This is a plain paragraph with no markers."
        paras = _split_paragraphs(text)
        assert len(paras) == 1
        assert paras[0]["num"] is None
        assert "plain paragraph" in paras[0]["text"]

    def test_single_paragraph(self):
        text = "[¶1] Only one paragraph here."
        paras = _split_paragraphs(text)
        assert len(paras) == 1
        assert paras[0]["num"] == 1

    def test_no_space_after_pilcrow(self):
        text = "[¶1]First.\n\n[¶2]Second."
        paras = _split_paragraphs(text)
        assert len(paras) == 2
        assert "First." in paras[0]["text"]

    def test_high_paragraph_numbers(self):
        text = "[¶99] Ninety-nine.\n\n[¶100] One hundred."
        paras = _split_paragraphs(text)
        assert paras[0]["num"] == 99
        assert paras[1]["num"] == 100

    def test_paragraph_text_boundaries(self, sample_opinion):
        """Each paragraph's text should not bleed into the next."""
        paras = _split_paragraphs(sample_opinion)
        # ¶1 should contain Tracey but not Henderson
        assert "Tracey" in paras[0]["text"]
        assert "Henderson" not in paras[0]["text"]
        # ¶3 should contain Henderson
        assert "Henderson" in paras[2]["text"]


# ---------------------------------------------------------------------------
# _find_paragraph
# ---------------------------------------------------------------------------

class TestFindParagraph:
    def test_exact_match(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _find_paragraph(paras, "2023 ND 219")
        assert result is not None
        assert result["num"] == 1

    def test_different_paragraph(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _find_paragraph(paras, "2024 ND 42")
        assert result is not None
        assert result["num"] == 3

    def test_not_found(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _find_paragraph(paras, "2099 ND 999")
        assert result is None

    def test_whitespace_normalized_match(self):
        paras = [{"num": 1, "text": "See  State  v.  Henderson,  2024 ND 42."}]
        result = _find_paragraph(paras, "State v. Henderson, 2024 ND 42")
        assert result is not None

    def test_statute_citation(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _find_paragraph(paras, "N.D.C.C. § 14-05-24")
        assert result is not None
        assert result["num"] == 2


# ---------------------------------------------------------------------------
# _opinion_to_html
# ---------------------------------------------------------------------------

class TestOpinionToHtml:
    def test_paragraphs_have_anchors(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        html = _opinion_to_html(sample_opinion, paras)
        assert 'id="para-1"' in html
        assert 'id="para-2"' in html
        assert 'id="para-3"' in html
        assert 'id="para-4"' in html

    def test_paragraph_markers(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        html = _opinion_to_html(sample_opinion, paras)
        assert "[¶1]" in html
        assert "[¶4]" in html

    def test_text_is_escaped(self):
        text = '[¶1] The statute says "X < Y" and A & B.'
        paras = _split_paragraphs(text)
        html = _opinion_to_html(text, paras)
        assert "&lt;" in html
        assert "&amp;" in html
        assert "<script>" not in html

    def test_no_markers_fallback(self):
        text = "Plain text with no markers."
        paras = _split_paragraphs(text)
        html = _opinion_to_html(text, paras)
        assert "opinion-text" in html
        assert "Plain text" in html

    def test_header_before_first_paragraph(self):
        text = "Case Caption\nJudge Name\n\n[¶1] First paragraph."
        paras = _split_paragraphs(text)
        html = _opinion_to_html(text, paras)
        assert "opinion-header" in html
        assert "Case Caption" in html

    def test_no_header_when_starts_with_para(self):
        text = "[¶1] Starts immediately."
        paras = _split_paragraphs(text)
        html = _opinion_to_html(text, paras)
        assert "opinion-header" not in html

    def test_opinion_para_class(self, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        html = _opinion_to_html(sample_opinion, paras)
        assert html.count('class="opinion-para"') == 4


# ---------------------------------------------------------------------------
# _build_html
# ---------------------------------------------------------------------------

class TestBuildHtml:
    @pytest.fixture
    def citations_basic(self):
        """Citation data mimicking cite_check.py output."""
        return [
            {
                "cite_text": "2023 ND 219",
                "cite_type": "neutral_cite",
                "normalized": "2023 ND 219",
                "url": "https://www.ndcourts.gov/supreme-court/opinions/12345",
            },
            {
                "cite_text": "N.D.C.C. § 14-05-24",
                "cite_type": "statute",
                "normalized": "N.D.C.C. § 14-05-24",
                "url": "https://ndlegis.gov/cencode/t14c05.pdf",
            },
            {
                "cite_text": "2024 ND 42",
                "cite_type": "neutral_cite",
                "normalized": "2024 ND 42",
                "url": "https://www.ndcourts.gov/supreme-court/opinions/67890",
            },
            {
                "cite_text": "445 U.S. 684",
                "cite_type": "us_supreme_court",
                "normalized": "445 U.S. 684",
                "url": "https://supreme.justia.com/cases/federal/us/445/684/",
            },
            {
                "cite_text": "938 N.W.2d 897",
                "cite_type": "regional_reporter",
                "normalized": "938 N.W.2d 897",
                "url": "https://www.courtlistener.com/c/N.W.%202d/938/897/",
            },
        ]

    def test_produces_valid_html(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test Case", citations_basic, paras, "test", sample_opinion)
        assert result.startswith("<!DOCTYPE html>")
        assert "</html>" in result

    def test_embedded_data_is_valid_json(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test Case", citations_basic, paras, "test", sample_opinion)
        m = re.search(r"const DATA = (\[.*?\]);\s*\n", result, re.DOTALL)
        assert m is not None, "DATA array not found in HTML"
        data = json.loads(m.group(1))
        assert len(data) == 5

    def test_iframe_ok_for_nd_sources(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test Case", citations_basic, paras, "test", sample_opinion)
        m = re.search(r"const DATA = (\[.*?\]);\s*\n", result, re.DOTALL)
        data = json.loads(m.group(1))
        # ndcourts.gov → iframe OK
        assert data[0]["iframe_ok"] is True
        # ndlegis.gov → iframe OK
        assert data[1]["iframe_ok"] is True
        # Second ndcourts.gov → iframe OK
        assert data[2]["iframe_ok"] is True
        # justia → blocked
        assert data[3]["iframe_ok"] is False
        # courtlistener → blocked
        assert data[4]["iframe_ok"] is False

    def test_opinion_html_embedded(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test Case", citations_basic, paras, "test", sample_opinion)
        assert 'id="opinion-body"' in result
        assert 'id="para-1"' in result

    def test_via_map_attaches_provenance(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        via_map = {
            _via_key("2023 ND 219"): "ndlaw",   # matched by normalized
            _via_key("445 u.s.  684"): "CourtListener",  # case/whitespace-insensitive
        }
        result = _build_html("Test Case", citations_basic, paras, "test",
                             sample_opinion, via_map=via_map)
        data = json.loads(
            re.search(r"const DATA = (\[.*?\]);\s*\n", result, re.DOTALL).group(1))
        assert data[0]["via"] == "ndlaw"
        assert data[3]["via"] == "CourtListener"
        assert data[1]["via"] is None  # statute not in the map

    def test_no_via_map_leaves_via_none(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test Case", citations_basic, paras, "test", sample_opinion)
        data = json.loads(
            re.search(r"const DATA = (\[.*?\]);\s*\n", result, re.DOTALL).group(1))
        assert all(d["via"] is None for d in data)
        assert 'class="opinion-para"' in result

    def test_no_para_text_in_data(self, citations_basic, sample_opinion):
        """para_text is no longer in the JSON data — opinion is embedded as HTML."""
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test Case", citations_basic, paras, "test", sample_opinion)
        m = re.search(r"const DATA = (\[.*?\]);\s*\n", result, re.DOTALL)
        data = json.loads(m.group(1))
        for d in data:
            assert "para_text" not in d

    def test_paragraph_num_attached(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test Case", citations_basic, paras, "test", sample_opinion)
        m = re.search(r"const DATA = (\[.*?\]);\s*\n", result, re.DOTALL)
        data = json.loads(m.group(1))
        # 2023 ND 219 is in ¶1
        assert data[0]["para_num"] == 1

    def test_title_escaped_in_html(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html(
            'Test <script>alert("xss")</script>',
            citations_basic, paras, "test", sample_opinion
        )
        assert "<script>alert" not in result.split("<script>")[0]  # not in body
        assert "&lt;script&gt;" in result

    def test_has_iframe_css(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test", citations_basic, paras, "test", sample_opinion)
        assert ".pane-src iframe" in result

    def test_has_open_tab_button_css(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test", citations_basic, paras, "test", sample_opinion)
        assert ".open-tab-btn" in result

    def test_citation_count_in_header(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test", citations_basic, paras, "test", sample_opinion)
        assert "Citations (5)" in result

    def test_notes_input_in_action_bar(self, citations_basic, sample_opinion):
        paras = _split_paragraphs(sample_opinion)
        result = _build_html("Test", citations_basic, paras, "test", sample_opinion)
        assert 'id="notes-input"' in result
        # No textarea — notes is now an input
        assert "<textarea" not in result


# ---------------------------------------------------------------------------
# JS content checks
# ---------------------------------------------------------------------------

class TestJsContent:
    def test_iframe_ok_branch_in_js(self):
        import cite_review
        js = cite_review._JS
        assert "d.iframe_ok" in js

    def test_scrollIntoView_in_js(self):
        import cite_review
        js = cite_review._JS
        assert "scrollIntoView" in js

    def test_active_para_class_in_js(self):
        import cite_review
        js = cite_review._JS
        assert "active-para" in js

    def test_open_tab_btn_in_js(self):
        import cite_review
        js = cite_review._JS
        assert "open-tab-btn" in js

    def test_no_local_content_in_js(self):
        """local_content logic should be completely removed."""
        import cite_review
        js = cite_review._JS
        assert "local_content" not in js

    def test_notes_input_not_textarea(self):
        import cite_review
        js = cite_review._JS
        assert "notes-input" in js
        assert "notes-ta" not in js


# ---------------------------------------------------------------------------
# iframe domain list
# ---------------------------------------------------------------------------

class TestIframeOkDomains:
    def test_ndcourts_allowed(self):
        assert "www.ndcourts.gov" in _IFRAME_OK_DOMAINS
        assert "ndcourts.gov" in _IFRAME_OK_DOMAINS

    def test_ndlegis_allowed(self):
        assert "ndlegis.gov" in _IFRAME_OK_DOMAINS

    def test_courtlistener_blocked(self):
        assert "www.courtlistener.com" not in _IFRAME_OK_DOMAINS

    def test_justia_blocked(self):
        assert "supreme.justia.com" not in _IFRAME_OK_DOMAINS


# ---------------------------------------------------------------------------
# Occurrence-level review (positions, grouping, ndlaw metadata, passages)
# ---------------------------------------------------------------------------

def _data(html_str):
    m = re.search(r"const DATA = (\[.*?\]);\s*\n", html_str, re.DOTALL)
    return json.loads(m.group(1))


class TestOccurrenceReview:
    OPINION = (
        "[¶1] We held the statute unambiguous. Olson v. Estate of Olson, "
        "2024 ND 156, ¶ 7, 10 N.W.3d 500.\n\n"
        "[¶2] Later discussion. See Olson, 2024 ND 156, ¶ 12.\n\n"
        "[¶3] Also 2024 ND 156 at ¶ 21. Then Id. ¶ 23. Id. ¶ 23.\n"
    )

    @pytest.fixture
    def entries(self, tmp_path):
        from cite_check import scan_opinion
        return scan_opinion(self.OPINION, sources_dir=str(tmp_path))

    def test_every_occurrence_is_an_entry(self, entries):
        texts = [e["cite_text"] for e in entries]
        assert "2024 ND 156, ¶ 12" in texts        # comma-form repeat
        assert "2024 ND 156 at ¶ 21" in texts      # at-form repeat
        assert texts.count("Id. ¶ 23") == 2        # both Id. occurrences

    def test_positions_map_to_paragraphs_and_occurrences(self, entries, tmp_path):
        from cite_review import _build_html, _split_paragraphs
        paras = _split_paragraphs(self.OPINION)
        html_str = _build_html("t", entries, paras, "k", self.OPINION)
        data = _data(html_str)
        by_text = {}
        for d in data:
            by_text.setdefault(d["cite_text"], []).append(d)
        assert by_text["2024 ND 156, ¶ 12"][0]["para_num"] == 2
        ids = by_text["Id. ¶ 23"]
        assert [d["para_num"] for d in ids] == [3, 3]
        assert sorted(d["occurrence"] for d in ids) == [0, 1]

    def test_repeats_and_pins_group_under_authority(self, entries):
        from cite_review import _build_html, _dedup_parallel_citations, _split_paragraphs
        kept, alias = _dedup_parallel_citations(entries)
        paras = _split_paragraphs(self.OPINION)
        html_str = _build_html("t", kept, paras, "k", self.OPINION,
                               authority_alias=alias)
        data = _data(html_str)
        authorities = {d["authority"] for d in data}
        assert authorities == {"2024 ND 156"}

    def test_parallel_alias_returned(self, entries):
        from cite_review import _dedup_parallel_citations
        kept, alias = _dedup_parallel_citations(entries)
        assert alias.get("10 N.W.3d 500") == "2024 ND 156"
        assert all(e["normalized"] != "10 N.W.3d 500" for e in kept)

    def test_pin_inherits_parent_source(self, entries, tmp_path):
        from cite_review import _build_html, _split_paragraphs
        from cite_check import scan_opinion, source_path
        source_path("2024 ND 156", tmp_path).write_text(
            "[¶ 23] Cited text.", encoding="utf-8")
        entries = scan_opinion(self.OPINION, sources_dir=str(tmp_path))
        paras = _split_paragraphs(self.OPINION)
        html_str = _build_html("t", entries, paras, "k", self.OPINION)
        data = _data(html_str)
        id_entries = [d for d in data if d["cite_text"] == "Id. ¶ 23"]
        assert all(d["source_key"] for d in id_entries)
        assert all(d["pin_anchor"] == "23" for d in id_entries)


class TestSourcesMeta:
    def test_direct_url_overrides_search_url(self, sample_opinion):
        from cite_review import _build_html, _split_paragraphs, _via_key
        entries = [{
            "cite_text": "2023 ND 219", "cite_type": "neutral_cite",
            "normalized": "2023 ND 219",
            "url": ("https://www.ndcourts.gov/supreme-court/opinions"
                    "?cit1=2023&citType=ND&cit2=219&pageSize=10&sortOrder=1"),
        }]
        meta = {_via_key("2023 ND 219"): {
            "case_name": "Tracey v. Tracey",
            "url": "https://www.ndcourts.gov/supreme-court/opinions/99999",
            "url_source": "ndcourts.gov", "via": "ndlaw",
        }}
        paras = _split_paragraphs(sample_opinion)
        html_str = _build_html("t", entries, paras, "k", sample_opinion,
                               sources_meta=meta)
        d = _data(html_str)[0]
        assert d["url"] == "https://www.ndcourts.gov/supreme-court/opinions/99999"
        assert d["case_name"] == "Tracey v. Tracey"
        assert d["via"] == "ndlaw"

    def test_via_json_outranks_meta_via(self, sample_opinion):
        from cite_review import _build_html, _split_paragraphs, _via_key
        entries = [{"cite_text": "2023 ND 219", "cite_type": "neutral_cite",
                    "normalized": "2023 ND 219", "url": None}]
        meta = {_via_key("2023 ND 219"): {"via": "ndlaw"}}
        via = {_via_key("2023 ND 219"): "ndlaw"}
        paras = _split_paragraphs(sample_opinion)
        html_str = _build_html("t", entries, paras, "k", sample_opinion,
                               sources_meta=meta, via_map=via)
        assert _data(html_str)[0]["via"] == "ndlaw"


class TestPassages:
    def test_passage_attached_by_page(self, sample_opinion):
        from cite_review import _build_html, _split_paragraphs
        entries = [{
            "cite_text": "512 F.3d at 363", "cite_type": "pin_cite",
            "normalized": "512 F.3d at 363",
            "parent_normalized": "512 F.3d 210",
            "pin_page": "363", "url": None,
        }]
        passages = [{"cite": "512 F.3d 210", "page": "363",
                     "text": "The exact passage."}]
        paras = _split_paragraphs(sample_opinion)
        html_str = _build_html("t", entries, paras, "k", sample_opinion,
                               passages=passages)
        assert _data(html_str)[0]["passage"] == "The exact passage."

    def test_no_passage_when_full_source_embedded(self, sample_opinion, tmp_path):
        from cite_review import _build_html, _split_paragraphs
        ref = tmp_path / "ref.md"
        ref.write_text("[¶ 5] Full text here.", encoding="utf-8")
        entries = [{
            "cite_text": "2023 ND 219, ¶ 5", "cite_type": "neutral_cite",
            "normalized": "2023 ND 219", "pinpoint": "¶ 5", "url": None,
            "local_path": str(ref), "local_exists": True,
        }]
        passages = [{"cite": "2023 ND 219", "paragraph": "5", "text": "p"}]
        paras = _split_paragraphs(sample_opinion)
        html_str = _build_html("t", entries, paras, "k", sample_opinion,
                               passages=passages)
        d = _data(html_str)[0]
        assert d["source_key"] and d["passage"] is None


class TestPdfjsViewerGate:
    def test_search_url_rejected(self):
        from cite_review import _needs_pdfjs_viewer
        url = ("https://www.ndcourts.gov/supreme-court/opinions"
               "?cit1=2025&citType=ND&cit2=130&pageSize=10&sortOrder=1")
        assert not _needs_pdfjs_viewer(url, "¶ 12")

    def test_direct_opinion_url_accepted(self):
        from cite_review import _needs_pdfjs_viewer
        url = "https://www.ndcourts.gov/supreme-court/opinions/192393"
        assert _needs_pdfjs_viewer(url, "¶ 12")

    def test_no_pinpoint_rejected(self):
        from cite_review import _needs_pdfjs_viewer
        url = "https://www.ndcourts.gov/supreme-court/opinions/192393"
        assert not _needs_pdfjs_viewer(url, None)


# ---------------------------------------------------------------------------
# Frontmatter header card (pre-1997 court-archive corpus exports)
# ---------------------------------------------------------------------------

class TestFrontmatterCard:
    FM_TEXT = (
        '---\n'
        'title: "State v. Himmerick"\n'
        'title_full: "STATE of North Dakota v. LaNora R. HIMMERICK"\n'
        'court: "North Dakota Supreme Court"\n'
        'date_filed: 1993-04-27\n'
        'citations:\n'
        ' - "499 N.W.2d 568"\n'
        ' - "1993 WL 129240"\n'
        'judges: "Neumann, Vande Walle"\n'
        'docket_number: "Cr. 920173"\n'
        '---\n'
        '\n'
        'IN THE SUPREME COURT\n'
        '\n'
        'Opinion body text here.\n'
    )

    def test_split_frontmatter(self):
        from cite_review import _split_frontmatter
        meta, body = _split_frontmatter(self.FM_TEXT)
        assert meta["title"] == "State v. Himmerick"
        assert meta["citations"] == ["499 N.W.2d 568", "1993 WL 129240"]
        assert meta["date_filed"] == "1993-04-27"
        assert "---" not in body
        assert "Opinion body text" in body

    def test_card_rendered_not_raw(self):
        from cite_review import _md_to_html
        out = _md_to_html(self.FM_TEXT)
        assert 'src-meta-card' in out
        assert 'State v. Himmerick' in out
        assert '499 N.W.2d 568 · 1993 WL 129240' in out
        assert 'Judges: Neumann' in out
        # the raw YAML must not leak into the rendered body
        assert 'title_full:' not in out
        assert '<p>\n---' not in out

    def test_no_frontmatter_passthrough(self):
        from cite_review import _md_to_html, _split_frontmatter
        text = "IN THE SUPREME COURT\n\n[¶ 1] Body."
        meta, body = _split_frontmatter(text)
        assert meta == {} and body == text
        assert 'src-meta-card' not in _md_to_html(text)

    def test_malformed_frontmatter_left_untouched(self):
        from cite_review import _split_frontmatter
        text = "---\nnot yaml at all !!\n---\nBody."
        meta, body = _split_frontmatter(text)
        assert meta == {} and body == text

    def test_unterminated_fence_left_untouched(self):
        from cite_review import _split_frontmatter
        text = "---\ntitle: x\nno closing fence"
        meta, body = _split_frontmatter(text)
        assert meta == {} and body == text


# ---------------------------------------------------------------------------
# ndlaw.org reading copies
# ---------------------------------------------------------------------------

class TestNdlawUrl:
    def test_free_text_resolver_form(self):
        url = _ndlaw_url("2020 ND 30", None, "https://ndlaw.org")
        assert url == "https://ndlaw.org/cite/2020%20ND%2030"

    def test_pinpoint_becomes_paragraph_fragment(self):
        """The fragment rides through the resolver's 301 (RFC 7231 §7.1.2);
        verified in Chrome landing on /2020ND30#p14."""
        url = _ndlaw_url("2020 ND 30", "14", "https://ndlaw.org")
        assert url == "https://ndlaw.org/cite/2020%20ND%2030#p14"

    def test_section_sign_and_spaces_encoded(self):
        url = _ndlaw_url("N.D.C.C. § 14-09-06.2", None, "https://ndlaw.org")
        assert " " not in url and "§" not in url
        assert url.endswith("/cite/N.D.C.C.%20%C2%A7%2014-09-06.2")

    def test_trailing_slash_on_base_not_doubled(self):
        assert _ndlaw_url("2020 ND 30", None, "http://127.0.0.1:8777/") == \
            "http://127.0.0.1:8777/cite/2020%20ND%2030"

    def test_no_citation_no_url(self):
        assert _ndlaw_url(None, "14", "https://ndlaw.org") is None

    def test_page_pin_becomes_star_fragment(self):
        """Page pins on pre-neutral-cite opinions ride ndlaw's [*N] star-page
        anchors (id="starN")."""
        url = _ndlaw_url("217 N.W.2d 771", None, "https://ndlaw.org",
                         page_anchor="776")
        assert url == "https://ndlaw.org/cite/217%20N.W.2d%20771#star776"

    def test_paragraph_anchor_wins_over_page_anchor(self):
        url = _ndlaw_url("2020 ND 30", "14", "https://ndlaw.org",
                         page_anchor="776")
        assert url.endswith("#p14")


class TestStarPageAnchors:
    OPINION = ("[¶1] See Johnson v. Hassett, 217 N.W.2d 771 (N.D. 1974). "
               "More text. Id. at 776-77.\n")

    @pytest.fixture
    def entries(self, tmp_path):
        from cite_check import scan_opinion
        return scan_opinion(self.OPINION, sources_dir=str(tmp_path))

    def test_md_to_html_anchors_star_pages(self):
        from cite_review import _md_to_html
        out = _md_to_html("Some text [*774] more text.")
        assert '<span class="star-anchor" id="pg-774">[&#42;774]</span>' in out

    def test_star_marker_pairs_do_not_become_italics(self):
        """Two markers in one paragraph must not let the italic pass pair
        their asterisks across the intervening text."""
        from cite_review import _md_to_html
        out = _md_to_html("start [*773] middle [*774] end.")
        assert "<em>" not in out
        assert 'id="pg-773"' in out and 'id="pg-774"' in out

    def test_page_pin_gets_page_anchor_and_star_fragment(self, entries):
        # A regional-reporter ND case is ndlaw-eligible only through its
        # ndlaw_export metadata entry (jurisdiction is "us").
        from cite_review import _via_key
        meta = {_via_key("217 N.W.2d 771"): {
            "case_name": "Johnson v. Hassett", "via": "ndlaw"}}
        paras = _split_paragraphs(self.OPINION)
        data = _data(_build_html("t", entries, paras, "k", self.OPINION,
                                 sources_meta=meta))
        pin = next(d for d in data if d["cite_type"] == "pin_cite")
        assert pin["page_anchor"] == "776"
        assert pin["pin_anchor"] is None
        assert pin["ndlaw_url"].endswith("#star776")

    def test_full_cite_trailing_pin_gets_page_anchor(self):
        """An initial full cite with a trailing page pin ("259 N.W.2d 621,
        627") opens the source at the pinned page, same as a short form."""
        opinion = ("[¶1] State ex rel. Olson v. Maxwell, 259 N.W.2d 621, 627 "
                   "(N.D. 1977).\n")
        from cite_check import scan_opinion
        from cite_review import _via_key
        ents = scan_opinion(opinion, sources_dir="/tmp/nonexistent-refs")
        meta = {_via_key("259 N.W.2d 621"): {
            "case_name": "State ex rel. Olson v. Maxwell", "via": "ndlaw"}}
        paras = _split_paragraphs(opinion)
        data = _data(_build_html("t", ents, paras, "k", opinion,
                                 sources_meta=meta))
        d = next(x for x in data if x["normalized"] == "259 N.W.2d 621")
        assert d["pinpoint"] == "at 627"
        assert d["page_anchor"] == "627"
        assert d["ndlaw_url"].endswith("#star627")

    def test_us_reports_pin_opens_loc_pdf_at_page(self):
        """A pinned U.S. Reports cite opens the LOC per-case scan at the
        pinned PDF page (pin − first page + 1)."""
        opinion = "[¶1] R.A.V. v. St. Paul, 505 U.S. 377, 391 (1992).\n"
        from cite_check import scan_opinion
        ents = scan_opinion(opinion, sources_dir="/tmp/nonexistent-refs")
        paras = _split_paragraphs(opinion)
        data = _data(_build_html("t", ents, paras, "k", opinion))
        d = next(x for x in data if x["normalized"] == "505 U.S. 377")
        assert d["official_pdf"]["url"].endswith("usrep505377.pdf#page=15")

    def test_paragraph_pins_unaffected(self, entries):
        opinion = "[¶1] See Olson v. Olson, 2024 ND 156, ¶ 7.\n"
        from cite_check import scan_opinion
        ents = scan_opinion(opinion, sources_dir="/tmp/nonexistent-refs")
        paras = _split_paragraphs(opinion)
        data = _data(_build_html("t", ents, paras, "k", opinion))
        d = next(x for x in data if x["normalized"] == "2024 ND 156")
        assert d["pin_anchor"] == "7"
        assert d["page_anchor"] is None
        assert d["ndlaw_url"].endswith("#p7")


class TestNdlawEligibility:
    def test_nd_jurisdiction_eligible(self):
        for t in ("neutral_cite", "statute", "constitution", "court_rule",
                  "regulation"):
            assert _ndlaw_eligible({"cite_type": t, "jurisdiction": "nd"},
                                   {}), t

    def test_foreign_authority_not_eligible(self):
        assert not _ndlaw_eligible(
            {"cite_type": "us_supreme_court", "jurisdiction": "us"}, {})

    def test_pre_1997_nd_case_eligible_via_corpus_hit(self):
        """jetcite marks '355 N.W.2d 16' jurisdiction 'us' — the reporter is
        regional. Only an ndlaw metadata entry proves it is a ND case."""
        cite = {"cite_type": "regional_reporter", "jurisdiction": "us"}
        assert not _ndlaw_eligible(cite, {})
        assert _ndlaw_eligible(cite, {"case_name": "State v. Hersch"})

    def test_local_file_metadata_is_not_a_corpus_hit(self):
        """An out-of-state opinion supplied as a PDF opened on ndlaw.org's 404 page."""
        cite = {"jurisdiction": "us", "normalized": "2022 WL 9999999"}
        assert not _ndlaw_eligible(cite, {"via": "local", "pdf": "slip.pdf"})
        assert _ndlaw_eligible(cite, {"via": "ndlaw"})
        assert _ndlaw_eligible(cite, {"case_name": "State v. Baker"})

    def test_regional_reporter_alone_never_qualifies(self):
        """N.W.2d carries six states besides North Dakota; a guess here would
        iframe ndlaw's 404 page instead of the authority."""
        assert not _ndlaw_eligible(
            {"cite_type": "regional_reporter", "jurisdiction": "us",
             "normalized": "355 N.W.2d 16"}, {})


class TestNdlawInHtml:
    OPINION = ("[¶1] See Olson v. Olson, 2024 ND 156, ¶ 7. Under "
               "N.D.C.C. § 14-09-06.2 and N.D.R.App.P. 4(a). "
               "But see 347 U.S. 483.\n")

    @pytest.fixture
    def entries(self, tmp_path):
        from cite_check import scan_opinion
        return scan_opinion(self.OPINION, sources_dir=str(tmp_path))

    def test_nd_entries_get_urls_foreign_do_not(self, entries):
        paras = _split_paragraphs(self.OPINION)
        data = _data(_build_html("t", entries, paras, "k", self.OPINION))
        by_norm = {d["normalized"]: d for d in data}
        assert by_norm["2024 ND 156"]["ndlaw_url"].startswith(
            "https://ndlaw.org/cite/")
        assert by_norm["N.D.C.C. § 14-09-06.2"]["ndlaw_url"] is not None
        assert by_norm["N.D.R.App.P. 4"]["ndlaw_url"] is not None
        assert by_norm["347 U.S. 483"]["ndlaw_url"] is None

    def test_pinpoint_fragment_present_for_opinion(self, entries):
        paras = _split_paragraphs(self.OPINION)
        data = _data(_build_html("t", entries, paras, "k", self.OPINION))
        url = {d["normalized"]: d for d in data}["2024 ND 156"]["ndlaw_url"]
        assert url.endswith("#p7")

    def test_base_url_override(self, entries):
        paras = _split_paragraphs(self.OPINION)
        data = _data(_build_html("t", entries, paras, "k", self.OPINION,
                                 ndlaw_base="http://127.0.0.1:8777"))
        urls = [d["ndlaw_url"] for d in data if d["ndlaw_url"]]
        assert urls and all(u.startswith("http://127.0.0.1:8777/cite/")
                            for u in urls)

    def test_disabled_when_base_is_none(self, entries):
        paras = _split_paragraphs(self.OPINION)
        data = _data(_build_html("t", entries, paras, "k", self.OPINION,
                                 ndlaw_base=None))
        assert all(d["ndlaw_url"] is None for d in data)

    def test_header_carries_the_mode_control(self, entries):
        """The pane header names the view showing and cycles on click; the
        provenance badge rides beside it."""
        paras = _split_paragraphs(self.OPINION)
        html_str = _build_html("t", entries, paras, "k", self.OPINION)
        assert 'class="ptitle src-mode"' in html_str      # header button
        assert 'class="src-badge"' in html_str
        assert "modeBtn.onclick" in html_str
        assert "window._cycleSource" in html_str
        for label in ("ndlaw.org", "Web source", "Local reference"):
            assert label in html_str, label

    def test_mode_order_puts_ndlaw_first_and_local_last(self, entries):
        """modes[0] is the default view; the cycle order is the array order."""
        paras = _split_paragraphs(self.OPINION)
        html_str = _build_html("t", entries, paras, "k", self.OPINION)
        block = html_str[html_str.index("var modes = []"):
                         html_str.index("var curMode = 0")]
        assert block.index("'ndlaw'") < block.index("'avalon'") < \
            block.index("'officialpdf'") < block.index("'weburl'") < \
            block.index("'local'")

    def test_web_source_provenance_labels(self, entries):
        """The web-source pane names the actual host and reserves the
        "official" badge for the issuing government entity — CourtListener
        and Justia are labeled unofficial."""
        paras = _split_paragraphs(self.OPINION)
        data = _data(_build_html("t", entries, paras, "k", self.OPINION))
        by_norm = {d["normalized"]: d for d in data}
        us = by_norm["347 U.S. 483"]
        assert us["url_label"] == "Justia"
        assert us["url_badge"] == "unofficial"
        rule = by_norm["N.D.R.App.P. 4"]
        assert rule["url_label"] == "ndcourts.gov"
        assert rule["url_badge"] == "official"

    def test_us_constitution_gets_official_congress_gov(self):
        """U.S. Const. cites link to the Constitution Annotated
        (constitution.congress.gov) as the official source, with the section
        anchor in the fragment."""
        opinion = "[¶1] See U.S. Const. amend. XIV, § 1.\n"
        from cite_check import scan_opinion
        ents = scan_opinion(opinion, sources_dir="/tmp/nonexistent-refs")
        paras = _split_paragraphs(opinion)
        data = _data(_build_html("t", ents, paras, "k", opinion))
        d = next(x for x in data if x["cite_type"] == "constitution")
        assert d["url"] == ("https://constitution.congress.gov/constitution/"
                            "amendment-14/#amendment-14-section-1")
        assert d["url_label"] == "congress.gov"
        assert d["url_badge"] == "official"
        # Avalon (frameable Yale transcription) is the embedded reading pane
        assert d["avalon_url"] == (
            "https://avalon.law.yale.edu/18th_century/amend1.asp#14")

    def test_us_reports_cite_carries_official_print_pdf(self, entries):
        """A U.S. Reports cite within LOC coverage gets a link-only
        official-print PDF mode (per-case scan)."""
        paras = _split_paragraphs(self.OPINION)
        data = _data(_build_html("t", entries, paras, "k", self.OPINION))
        us = {d["normalized"]: d for d in data}["347 U.S. 483"]
        assert us["official_pdf"]["url"].endswith("usrep347483.pdf")
        assert us["official_pdf"]["badge_cls"] == "is-official"
        # ND authorities have no official_pdf source
        nd = {d["normalized"]: d for d in data}["2024 ND 156"]
        assert nd["official_pdf"] is None

    def test_body_renderers_do_not_repeat_the_header_url(self, entries):
        """The header owns the URL for the current view. An in-body link bar
        would duplicate it and could disagree after a mode switch."""
        paras = _split_paragraphs(self.OPINION)
        html_str = _build_html("t", entries, paras, "k", self.OPINION)
        block = html_str[html_str.index("function renderLocal"):
                         html_str.index("var modes = []")]
        assert "source-link-bar" not in block
        assert "local-toggle" not in block

    def test_retired_toggle_machinery_fully_removed(self, entries):
        """Chips and their globals are gone — no dead CSS, no dead handlers."""
        paras = _split_paragraphs(self.OPINION)
        html_str = _build_html("t", entries, paras, "k", self.OPINION)
        for dead in ("local-toggle", "pane-toggles", "source-link-bar",
                     "_showOfficial", "_showNdlaw", "_showIframe"):
            assert dead not in html_str, dead


class TestOfficialSourceDomains:
    """Every ND authority type resolves to a publisher we can frame, so the
    official half of the toggle renders inline rather than punting to a tab."""

    @pytest.mark.parametrize("host", [
        "www.ndcourts.gov",   # opinion PDFs, court rules as HTML
        "ndlegis.gov",        # N.D.C.C. and N.D.A.C. PDFs
        "ndconst.org",        # ND Constitution HTML
    ])
    def test_official_publishers_are_iframe_ok(self, host):
        assert host in _IFRAME_OK_DOMAINS


# ---------------------------------------------------------------------------
# The generated page must actually run
# ---------------------------------------------------------------------------

class TestGeneratedJavaScriptParses:
    """Every other test here asserts on substrings of the output, which cannot
    tell a working page from a broken one. A stray quote in a JS string
    literal once took out the whole script — DATA never defined, citation
    list empty, blank panes — while the substring assertions all passed. Parse
    what we emit.
    """

    @staticmethod
    def _scripts(html_str):
        return re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                          html_str, re.DOTALL)

    def _check(self, html_str, tmp_path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not on PATH")
        scripts = self._scripts(html_str)
        assert scripts, "no inline <script> found in generated page"
        for n, js in enumerate(scripts):
            f = tmp_path / f"emitted_{n}.js"
            f.write_text(js, encoding="utf-8")
            r = subprocess.run([node, "--check", str(f)],
                               capture_output=True, text=True)
            assert r.returncode == 0, (
                f"emitted <script> #{n} is not valid JavaScript:\n{r.stderr}")

    def test_minimal_page_parses(self, sample_opinion, tmp_path):
        paras = _split_paragraphs(sample_opinion)
        cites = [{"cite_text": "2023 ND 219", "cite_type": "neutral_cite",
                  "normalized": "2023 ND 219", "jurisdiction": "nd",
                  "url": "https://www.ndcourts.gov/supreme-court/opinions/1"}]
        self._check(_build_html("t", cites, paras, "k", sample_opinion),
                    tmp_path)

    def test_page_with_every_source_mode_parses(self, sample_opinion, tmp_path):
        """Exercises the ndlaw / official / local branches together — the
        apostrophe that broke the page lived in the official branch."""
        paras = _split_paragraphs(sample_opinion)
        cites = [
            {"cite_text": "2023 ND 219", "cite_type": "neutral_cite",
             "normalized": "2023 ND 219", "jurisdiction": "nd",
             "pinpoint": "¶ 14",
             "url": "https://www.ndcourts.gov/supreme-court/opinions/1"},
            {"cite_text": "N.D.C.C. § 14-05-24", "cite_type": "statute",
             "normalized": "N.D.C.C. § 14-05-24", "jurisdiction": "nd",
             "url": "https://ndlegis.gov/cencode/t14c05.pdf"},
            {"cite_text": "445 U.S. 684", "cite_type": "us_supreme_court",
             "normalized": "445 U.S. 684", "jurisdiction": "us",
             "url": "https://supreme.justia.com/cases/federal/us/445/684/"},
        ]
        self._check(_build_html("t", cites, paras, "k", sample_opinion),
                    tmp_path)

    def test_ndlaw_disabled_page_parses(self, sample_opinion, tmp_path):
        paras = _split_paragraphs(sample_opinion)
        cites = [{"cite_text": "2023 ND 219", "cite_type": "neutral_cite",
                  "normalized": "2023 ND 219", "jurisdiction": "nd",
                  "url": "https://www.ndcourts.gov/supreme-court/opinions/1"}]
        self._check(_build_html("t", cites, paras, "k", sample_opinion,
                                ndlaw_base=None), tmp_path)


# ---------------------------------------------------------------------------
# Supplied authorities (Pass 3D)
#
# Sources the citation parser cannot recognize -- convention journals,
# treatises, archival material -- whose copies live in the project directory.
# They review in the citations lane, not the facts lane: the question is the
# citation question, so they share the grouped sidebar and the keybindings.
# ---------------------------------------------------------------------------

class TestLoadAuthorities:
    def _write(self, tmp_path, payload):
        p = tmp_path / "authorities.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    def test_loads_bare_array_and_wrapper(self, tmp_path):
        entry = {"title": "Convention Journal (1889)", "kind": "journal"}
        assert len(_load_authorities(self._write(tmp_path, [entry]))) == 1
        assert len(_load_authorities(
            self._write(tmp_path, {"authorities": [entry]}))) == 1

    def test_title_is_required(self, tmp_path):
        got = _load_authorities(self._write(tmp_path, [
            {"kind": "journal"}, {"title": "  "}, {"title": "Real Title"},
            "not-a-dict",
        ]))
        assert [a["title"] for a in got] == ["Real Title"]

    def test_short_defaults_to_title(self, tmp_path):
        got = _load_authorities(self._write(tmp_path, [{"title": "A Long Title"}]))
        assert got[0]["short"] == "A Long Title"

    def test_unknown_kind_falls_back_to_other(self, tmp_path):
        got = _load_authorities(self._write(tmp_path, [
            {"title": "X", "kind": "grimoire"},
            {"title": "Y", "kind": "TREATISE"},
        ]))
        assert got[0]["authority_kind"] == "other"
        assert got[1]["authority_kind"] == "treatise"

    def test_via_defaults_to_supplied(self, tmp_path):
        got = _load_authorities(self._write(tmp_path, [
            {"title": "X"}, {"title": "Y", "via": "ocr"},
        ]))
        assert got[0]["via"] == "supplied"
        assert got[1]["via"] == "ocr"

    def test_sources_keep_the_facts_shape(self, tmp_path):
        """Shared shape is deliberate: one resolver, one viewer path."""
        got = _load_authorities(self._write(tmp_path, [{
            "title": "X",
            "sources": [{"raw": "Journal 157", "file": "authorities/j.pdf",
                         "page": 5, "quote": "the committee reported"},
                        "junk"],
        }]))
        assert len(got[0]["sources"]) == 1
        assert got[0]["sources"][0]["page"] == 5


class TestAuthorityRendering:
    """_build_html needs fully-formed paragraphs, so go through the splitter."""

    @pytest.fixture
    def citations_basic(self):
        return [{
            "cite_text": "2024 ND 42",
            "cite_type": "neutral_cite",
            "normalized": "2024 ND 42",
            "url": "https://www.ndcourts.gov/supreme-court/opinions/67890",
        }]

    def _build(self, citations_basic, sample_opinion, authorities):
        paras = _split_paragraphs(sample_opinion)
        return _build_html("Test Case", citations_basic, paras, "test",
                           sample_opinion, authorities=authorities)

    def test_authority_becomes_its_own_entry_kind(self, citations_basic,
                                                  sample_opinion):
        html = self._build(citations_basic, sample_opinion,
                           _load_authorities_inline([{
                               "title": "Convention Journal (1889)",
                               "short": "Journal", "kind": "journal",
                               "para": "2"}]))
        assert '"kind": "authority"' in html
        assert "Convention Journal (1889)" in html

    def test_authority_is_not_filed_as_a_fact(self, citations_basic,
                                              sample_opinion):
        """Placement is the design decision under test."""
        html = self._build(citations_basic, sample_opinion,
                           _load_authorities_inline([
                               {"title": "Journal", "kind": "journal"}]))
        assert '"kind": "fact"' not in html

    def test_lane_filter_markup_present(self, citations_basic, sample_opinion):
        html = self._build(citations_basic, sample_opinion,
                           _load_authorities_inline([
                               {"title": "Journal", "kind": "journal"}]))
        assert "lane-filter" in html and "lane-chip" in html

    def test_no_authorities_renders_cleanly(self, citations_basic,
                                            sample_opinion):
        html = self._build(citations_basic, sample_opinion, [])
        assert '"kind": "authority"' not in html
        assert html.startswith("<!DOCTYPE html>")

    def test_repeated_authority_shares_one_grouping_key(self, citations_basic,
                                                        sample_opinion):
        """Two references to one work must group under a single header."""
        html = self._build(citations_basic, sample_opinion,
                           _load_authorities_inline([
                               {"title": "Journal (1889)", "para": "1"},
                               {"title": "Journal (1889)", "para": "2"}]))
        m = re.search(r"const DATA = (\[.*?\]);\s*\n", html, re.DOTALL)
        data = json.loads(m.group(1))
        auth = [d for d in data if d.get("kind") == "authority"]
        assert len(auth) == 2
        assert {a["authority"] for a in auth} == {"Journal (1889)"}


def _load_authorities_inline(payload):
    """Normalize an in-memory ledger without touching disk."""
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(payload, fh)
        path = Path(fh.name)
    try:
        return _load_authorities(path)
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Opinion pane headings: Roman numerals, letters, digits between ¶ markers
# ---------------------------------------------------------------------------

_HEADING_DIV_RE = re.compile(r'<div class="opinion-heading( level-\d)?">([^<]*)</div>')
_PARA_DIV_RE = re.compile(r'<div class="opinion-para"[^>]*>(.*?)</div>', re.S)

_OUTLINE = (
    "Smith v. Jones\n\n[¶1] Intro text.\n\nI\n\n[¶2] Facts here.\n\nII\n\n"
    "[¶3] Issue framing.\n\nA\n\n[¶4] Standard of review.\n\nB\n\n"
    "[¶5] Analysis.\n\n1\n\n[¶6] Sub-point.\n\nIII\n\n[¶7] Conclusion."
)


class TestOpinionHeadings:
    def _render(self, text, **kw):
        return _opinion_to_html(text, _split_paragraphs(text), **kw)

    def test_sub_headings_render_as_headings(self):
        html = self._render(_OUTLINE)
        heads = [m.group(2) for m in _HEADING_DIV_RE.finditer(html)]
        assert heads == ["I", "II", "A", "B", "1", "III"]
        for body in _PARA_DIV_RE.findall(html):
            assert not re.search(r"\n\s*(?:[IVX]+|[A-Z]|\d)\s*$", body), body

    def test_heading_levels(self):
        html = self._render(_OUTLINE)
        levels = {m.group(2): m.group(1) for m in _HEADING_DIV_RE.finditer(html)}
        assert levels["II"] == " level-1"
        assert levels["A"] == " level-2"
        assert levels["1"] == " level-3"

    def test_stacked_headings_in_order(self):
        text = "[¶1] End of part one.\n\nII\n\nA\n\n[¶2] Start of part two."
        html = self._render(text)
        heads = [m.group(2) for m in _HEADING_DIV_RE.finditer(html)]
        assert heads == ["II", "A"]
        assert html.index("II</div>") < html.index("A</div>") < html.index('id="para-2"')

    def test_trailing_capital_in_prose_not_split(self):
        text = "[¶1] Coverage falls under Plan A\n\n[¶2] Next paragraph."
        html = self._render(text)
        assert "opinion-heading" not in html
        assert "under Plan A" in html

    def test_transcript_answer_line_not_split(self):
        text = "[¶1] The exchange was:\n\nQ. Did you go?\n\nA. Yes.\n\n[¶2] Next."
        html = self._render(text)
        assert "opinion-heading" not in html
        assert "A. Yes." in html

    def test_lettered_heading_with_period(self):
        text = "[¶1] Text.\n\nA.\n\n[¶2] More."
        html = self._render(text)
        assert [m.group(2) for m in _HEADING_DIV_RE.finditer(html)] == ["A."]

    def test_italics_aligned_after_heading_strip(self):
        text = "[¶1] See Smith for the rule.\n\nA\n\n[¶2] Next."
        s = text.index("Smith")
        html = self._render(text, italic_spans=[(s, s + len("Smith"))])
        assert "<em>Smith</em>" in html
        assert [m.group(2) for m in _HEADING_DIV_RE.finditer(html)] == ["A"]

    def test_roman_after_single_newline_still_detected(self):
        text = "[¶1] Text.\nII\n[¶2] More."
        html = self._render(text)
        assert [m.group(2) for m in _HEADING_DIV_RE.finditer(html)] == ["II"]


# ---------------------------------------------------------------------------
# Short case names (source-pane header and sidebar group names)
# ---------------------------------------------------------------------------

class TestShortCaseName:
    @pytest.mark.parametrize("caption,expected", [
        ("Bice, et al. v. Petro-Hunt, L.L.C., et al.", "Bice"),
        ("Three Aces Properties v. United Rentals (North America), Inc.",
         "Three Aces Properties"),
        ("Powell, et al. v. Statoil Oil & Gas", "Powell"),
        ("Larson Latham Huettl v. Burckhard", "Larson Latham Huettl"),
        ("State v. Baker", "Baker"),
        ("State of North Dakota v. Smith, et al.", "Smith"),
        ("City of Fargo v. Jones", "Jones"),
        ("Cass County v. Doe", "Doe"),
        ("In Bice v. Petro-Hunt, L.L.C.", "Bice"),
        ("Mittelstaedt v. Santa Fe Mins., Inc.", "Mittelstaedt"),
        ("Antero Res. Corp. v. Airport Land Partners, Ltd.",
         "Antero Res. Corp."),
        ("Guardianship of Example", "Guardianship of Example"),
        ("Estate of Hogen, et al.", "Estate of Hogen"),
        ("", None),
        (None, None),
    ])
    def test_short_form(self, caption, expected):
        assert _short_case_name(caption) == expected

    def test_authority_shares_name_with_id_rows(self):
        entries = [
            {"authority": "2009 ND 124", "case_name":
             "Bice, et al. v. Petro-Hunt, L.L.C., et al.",
             "antecedent_name": "In Bice v. Petro-Hunt, L.L.C."},
            {"authority": "2009 ND 124", "case_name": None,
             "antecedent_name": None},          # an Id. row
            {"authority": "N.D.R.Civ.P. 56", "case_name": None,
             "antecedent_name": None},
        ]
        _assign_short_names(entries)
        assert [e["short_name"] for e in entries] == ["Bice", "Bice", None]
        assert entries[1]["full_name"].startswith("Bice, et al. v.")

    def test_fragment_antecedent_is_not_a_name(self):
        # jetcite can carry a fragment ("Inc.") as the antecedent; without an
        # ndlaw caption the header stays blank rather than say "Inc."
        entries = [{"authority": "2020 ND 258", "case_name": None,
                    "antecedent_name": "Inc."}]
        _assign_short_names(entries)
        assert entries[0]["short_name"] is None

    def test_antecedent_caption_used_without_ndlaw(self):
        entries = [{"authority": "1998 OK 7", "case_name": None,
                    "antecedent_name": "Mittelstaedt v. Santa Fe Mins., Inc."}]
        _assign_short_names(entries)
        assert entries[0]["short_name"] == "Mittelstaedt"


# ---------------------------------------------------------------------------
# Structure markers from extract_text.py: "# I" headings and "> " block quotes
# ---------------------------------------------------------------------------

_MARKED = (
    "Smith v. Jones\n\n[¶1] Intro text.\n\n# I\n\n[¶2] The exchange was:"
    "\n\n> Q. Did you go?\n\n> A. Yes.\n\nThat ended it.\n\n# II\n\n## A"
    "\n\n[¶3] Coverage falls under Plan A\n\n### 1\n\n[¶4] Sub-point."
    "\n\n# STANDARD OF REVIEW\n\n[¶5] Last."
)


class TestMarkedStructure:
    def _render(self, text, **kw):
        return _opinion_to_html(text, _split_paragraphs(text), **kw)

    def test_marked_headings_render_with_levels(self):
        html = self._render(_MARKED)
        heads = [(m.group(2), m.group(1)) for m in _HEADING_DIV_RE.finditer(html)]
        assert heads == [("I", " level-1"), ("II", " level-1"),
                         ("A", " level-2"), ("1", " level-3"),
                         ("STANDARD OF REVIEW", " level-1")]
        assert "#" not in re.sub(r"<[^>]+>", "", html)

    def test_markers_switch_off_text_shape_guessing(self):
        # A bare "A" after a blank line reads as a heading without markers
        # (TestOpinionHeadings); with markers in the text it is body text.
        text = "[¶1] Text.\n\n# I\n\n[¶2] Chose Plan\n\nA\n\n[¶3] More."
        html = self._render(text)
        assert [m.group(2) for m in _HEADING_DIV_RE.finditer(html)] == ["I"]

    def test_marked_block_quotes_render_without_the_marker(self):
        html = self._render(_MARKED)
        quotes = re.findall(
            r'<blockquote class="opinion-quote">(.*?)</blockquote>', html)
        assert quotes == ["Q. Did you go?", "A. Yes."]
        assert "&gt;" not in html
        assert "That ended it." in html

    def test_docx_quote_spans_and_markers_agree(self):
        # --docx recovers the same span the marker gives: one blockquote each.
        s = _MARKED.index("Q. Did you go?")
        html = self._render(_MARKED,
                            quote_spans=[(s, s + len("Q. Did you go?"))])
        assert html.count('<blockquote class="opinion-quote">') == 2
        assert "&gt;" not in html

    def test_italics_inside_marked_quote_stay_aligned(self):
        s = _MARKED.index("Yes")
        html = self._render(_MARKED, italic_spans=[(s, s + 3)])
        assert "A. <em>Yes</em>." in html


# ---------------------------------------------------------------------------
# A ¶ pinpoint the cited opinion does not contain
# ---------------------------------------------------------------------------

class TestMissingPinpoint:
    def _data_for(self, tmp_path, opinion, last_para=13, gap=None):
        from unittest.mock import patch
        from cite_check import scan_opinion, source_path
        with patch("jetcite.scanner.resolve_nd_opinion_urls"):
            src = source_path("2024 ND 156", tmp_path)
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text("Fiebiger v. Anderson\n\n" + "\n\n".join(
                f"[¶{n}] Text of paragraph {n}."
                for n in range(1, last_para + 1) if n != gap))
            ents = scan_opinion(opinion, sources_dir=str(tmp_path))
        paras = _split_paragraphs(opinion)
        return _data(_build_html("t", ents, paras, "k", opinion))

    def test_pin_past_the_last_paragraph_is_flagged(self, tmp_path):
        opinion = "[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 14.\n"
        d = next(x for x in self._data_for(tmp_path, opinion)
                 if x["normalized"] == "2024 ND 156")
        assert "¶ 14 is not in this opinion" in d["pin_missing"]
        assert "ends at ¶ 13" in d["pin_missing"]
        assert d["pin_warning"] == d["pin_missing"]
        # No fragment: it would leave the reader at the top without a word.
        assert "#" not in d["ndlaw_url"]

    def test_pin_that_exists_is_untouched(self, tmp_path):
        opinion = "[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 13.\n"
        d = next(x for x in self._data_for(tmp_path, opinion)
                 if x["normalized"] == "2024 ND 156")
        assert d["pin_missing"] is None
        assert d["ndlaw_url"].endswith("#p13")

    def test_short_form_pin_is_checked_against_its_parent(self, tmp_path):
        opinion = ("[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 3.\n\n"
                   "[¶2] The rule is settled. Id. ¶ 20.\n")
        data = self._data_for(tmp_path, opinion)
        pin = next(x for x in data if x["pin_anchor"] == "20")
        assert "¶ 20 is not in this opinion" in pin["pin_missing"]

    def test_gap_in_the_source_numbering_proves_nothing(self, tmp_path):
        # The cached text lost its [¶7] marker; a pin to ¶ 7 is not flagged.
        opinion = "[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 7.\n"
        d = next(x for x in self._data_for(tmp_path, opinion, gap=7)
                 if x["normalized"] == "2024 ND 156")
        assert d["pin_missing"] is None
        assert d["ndlaw_url"].endswith("#p7")

    def test_no_cached_text_means_no_finding(self):
        from cite_check import scan_opinion
        opinion = "[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 14.\n"
        ents = scan_opinion(opinion, sources_dir="/tmp/nonexistent-refs")
        data = _data(_build_html("t", ents, _split_paragraphs(opinion), "k",
                                 opinion))
        d = next(x for x in data if x["normalized"] == "2024 ND 156")
        assert d["pin_missing"] is None
        assert d["ndlaw_url"].endswith("#p14")

    def test_page_carries_the_note_markup(self, tmp_path):
        opinion = "[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 14.\n"
        from cite_check import scan_opinion
        html = _build_html("t", scan_opinion(opinion, sources_dir=None),
                           _split_paragraphs(opinion), "k", opinion)
        assert "class=\"pin-missing\"" in html and ".pin-missing {" in html


# ---------------------------------------------------------------------------
# Pinpoint ranges
#
# "Id. ¶¶ 12-19" opened at ¶ 12 of a 13-paragraph opinion with no warning, and
# a passage recorded for "7-9" was never shown.
# ---------------------------------------------------------------------------

class TestPinRanges:
    LEAD = "[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 3, 10 N.W.3d 500. "

    def _last(self, opinion, passages=None, sources_dir=None):
        from cite_check import scan_opinion
        return _data(_build_html(
            "t", scan_opinion(opinion, sources_dir=sources_dir),
            _split_paragraphs(opinion), "k", opinion, passages=passages))[-1]

    def _with_text(self, tmp_path, pin, gap=None):
        from cite_check import source_path
        source_path("2024 ND 156", tmp_path).write_text("\n\n".join(
            f"[¶{n}] Text of paragraph {n}." for n in range(1, 14) if n != gap))
        return self._last(self.LEAD + f"Id. {pin}.\n", sources_dir=str(tmp_path))

    def _with_ledger(self, pin, *keys):
        return self._last(self.LEAD + f"Id. {pin}.\n", passages=[
            {"cite": "2024 ND 156", "paragraph": k, "text": f"[¶{k}] text {k}"}
            for k in keys])

    @pytest.mark.parametrize("value, span", [
        ("7", (7, 7)), ("7-9", (7, 9)), ("¶¶ 7–9", (7, 9)), ("¶7-¶9", (7, 9)),
        ("at 776-77", (776, 777)), ("107-09", (107, 109)), ("744 n.3", (744, 744)),
        ("*6-*7", (6, 7)), ("1,521-1,523", (1521, 1523)), ("9-7", (9, 9)),
        ("", None), (None, None), (7, (7, 7)),
    ])
    def test_span(self, value, span):
        from cite_review import _pin_span
        assert _pin_span(value) == span

    @pytest.mark.parametrize("key", ["7, 12", "n.2", "7 n.2", "Syllabus 2"])
    def test_ledger_key_that_is_not_one_pinpoint_matches_nothing(self, key):
        from cite_review import _pin_span
        assert _pin_span(key, whole=True) is None

    def test_range_inside_the_opinion_is_untouched(self, tmp_path):
        d = self._with_text(tmp_path, "¶¶ 11-13")
        assert d["pin_missing"] is None
        assert d["ndlaw_url"].endswith("#p11")

    def test_range_running_past_the_end_is_flagged_and_still_opens(self, tmp_path):
        d = self._with_text(tmp_path, "¶¶ 12-19")
        assert "¶¶ 14-19 are not in this opinion" in d["pin_missing"]
        assert "ends at ¶ 13" in d["pin_missing"]
        assert d["pin_warning"] == d["pin_missing"]
        assert d["ndlaw_url"].endswith("#p12")

    def test_one_paragraph_past_the_end(self, tmp_path):
        d = self._with_text(tmp_path, "¶¶ 12-14")
        assert "¶ 14 is not in this opinion" in d["pin_missing"]

    def test_range_wholly_past_the_end_has_no_anchor(self, tmp_path):
        d = self._with_text(tmp_path, "¶¶ 15-19")
        assert "¶¶ 15-19 are not in this opinion" in d["pin_missing"]
        assert "#" not in d["ndlaw_url"]

    def test_gap_in_the_source_numbering_proves_nothing(self, tmp_path):
        assert self._with_text(tmp_path, "¶¶ 7-9", gap=8)["pin_missing"] is None

    def test_range_in_a_list_is_checked(self, tmp_path):
        opinion = self.LEAD + "Id. ¶¶ 7, 12-15.\n"
        self._with_text(tmp_path, "¶ 7")
        d = self._last(opinion, sources_dir=str(tmp_path))
        assert "¶¶ 14-15 are not in this opinion" in d["pin_missing"]

    def test_passage_recorded_for_each_paragraph(self):
        d = self._with_ledger("¶¶ 7-9", "9", "7", "8", "12")
        assert d["passage"] == "[¶7] text 7\n\n[¶8] text 8\n\n[¶9] text 9"
        assert d["passage_gap"] is None

    @pytest.mark.parametrize("key", ["7-9", "7–9", "¶¶ 7-9"])
    def test_passage_recorded_for_the_range(self, key):
        d = self._with_ledger("¶¶ 7-9", key)
        assert d["passage"].endswith(f"text {key}") and d["passage_gap"] is None

    def test_single_pinpoint_inside_a_recorded_range(self):
        assert self._with_ledger("¶ 8", "7-9")["passage"].endswith("text 7-9")
        # Its own entry is closer.
        assert self._with_ledger("¶ 8", "7-9", "8")["passage"].endswith("text 8")

    def test_paragraphs_with_no_passage_are_named(self):
        d = self._with_ledger("¶¶ 7-11", "8", "9")
        assert d["passage"] == "[¶8] text 8\n\n[¶9] text 9"
        assert d["passage_gap"] == "¶ 7, ¶¶ 10-11"

    def test_no_overlap_shows_nothing(self):
        d = self._with_ledger("¶¶ 7-9", "3", "12")
        assert (d["passage"], d["passage_gap"]) == (None, None)

    def test_page_range(self):
        opinion = "[¶1] Koller v. State, 512 N.W.2d 470, 477-78 (N.D. 1994).\n"
        entry = {"cite": "512 N.W.2d 470", "text": "quoted text"}
        d = self._last(opinion, passages=[{**entry, "page": "477-78"}])
        assert (d["passage"], d["passage_gap"]) == ("quoted text", None)
        d = self._last(opinion, passages=[{**entry, "page": "478"}])
        assert (d["passage"], d["passage_gap"]) == ("[*478] quoted text", "page 477")


# ---------------------------------------------------------------------------
# Pinpoint lists
#
# "Id. ¶¶ 7, 12" opened at ¶ 7 and never offered ¶ 12: the reviewer could mark
# the citation verified without knowing half of it had not been shown.
# ---------------------------------------------------------------------------

class TestPinLists:
    OPINION = (
        "[¶1] See Fiebiger v. Anderson, 2024 ND 156, ¶ 3, 10 N.W.3d 500. The "
        "board gave “full notice,” after which the owner “had ample "
        "time.” Id. ¶¶ 7, 12. The rule is settled.\n")

    def _data_for(self, tmp_path, opinion, last_para=13, **kw):
        from unittest.mock import patch
        from cite_check import scan_opinion, source_path
        with patch("jetcite.scanner.resolve_nd_opinion_urls"):
            source_path("2024 ND 156", tmp_path).write_text("\n\n".join(
                f"[¶{n}] Text of paragraph {n}." for n in range(1, last_para + 1)))
            ents = scan_opinion(opinion, sources_dir=str(tmp_path))
        return _data(_build_html("t", ents, _split_paragraphs(opinion), "k",
                                 opinion, **kw))

    def _list(self, data):
        return [d for d in data if d["pin_list"]]

    def test_each_pinpoint_is_its_own_entry(self, tmp_path):
        first, second = self._list(self._data_for(tmp_path, self.OPINION))
        assert [first["pin_anchor"], second["pin_anchor"]] == ["7", "12"]
        assert first["ndlaw_url"].endswith("#p7")
        assert second["ndlaw_url"].endswith("#p12")
        assert first["authority"] == second["authority"] == "2024 ND 156"
        assert first["source_key"] == second["source_key"] is not None

    def test_entries_have_distinct_review_state(self, tmp_path):
        first, second = self._list(self._data_for(tmp_path, self.OPINION))
        assert first["position"] != second["position"]
        # The first is what it was before lists were split.
        assert first["cite_text"] == "Id. ¶¶ 7"
        assert first["position"] == self.OPINION.index("Id. ¶¶")
        assert second["cite_text"] == "Id. ¶¶ 7, 12 [¶ 12]"

    def test_highlight_offsets_fall_on_the_pinpoint(self, tmp_path):
        for d, value in zip(self._list(self._data_for(tmp_path, self.OPINION)),
                            ("7", "12")):
            pl = d["pin_list"]
            assert pl["text"] == "Id. ¶¶ 7, 12"
            assert pl["text"][pl["start"]:pl["start"] + pl["length"]] == value

    def test_same_list_twice_in_a_paragraph(self, tmp_path):
        opinion = self.OPINION.rstrip() + " So we held. Id. ¶¶ 7, 12.\n"
        rows = self._list(self._data_for(tmp_path, opinion))
        assert [d["pin_list"]["occurrence"] for d in rows] == [0, 0, 1, 1]
        assert [d["occurrence"] for d in rows] == [0, 0, 1, 1]

    def test_every_member_is_checked_for_existence(self, tmp_path):
        opinion = self.OPINION.replace("7, 12", "7, 99")
        first, second = self._list(self._data_for(tmp_path, opinion))
        assert first["pin_missing"] is None
        assert "¶ 99 is not in this opinion" in second["pin_missing"]

    def test_page_list(self, tmp_path):
        opinion = ("[¶1] Koller v. State, 512 N.W.2d 470, 477, 480 "
                   "(N.D. 1994). Id. at 478, 481-82.\n")
        rows = self._list(self._data_for(tmp_path, opinion))
        assert [d["page_anchor"] for d in rows] == ["477", "480", "478", "481"]

    def test_passage_found_for_each_member(self, tmp_path):
        from cite_check import scan_opinion
        passages = [{"cite": "2024 ND 156", "paragraph": n, "text": f"text {n}"}
                    for n in ("7", "12")]
        data = _data(_build_html("t", scan_opinion(self.OPINION),
                                 _split_paragraphs(self.OPINION), "k",
                                 self.OPINION, passages=passages))
        assert [d["passage"] for d in self._list(data)] == ["text 7", "text 12"]

    def test_old_marks_land_on_the_first_member_only(self, tmp_path):
        import review_state as rs
        data = self._data_for(tmp_path, self.OPINION)
        old = {"schema": rs.SCHEMA, "schema_version": rs.SCHEMA_VERSION,
               "entries": [{"kind": "cite", "cite_text": "Id. ¶¶ 7",
                            "para_num": 1, "occurrence": 0,
                            "status": "verified", "notes": ""}]}
        restored = rs.build_restore(old, data)
        first, _ = self._list(data)
        assert list(restored.state) == [f"p{first['position']}"]

    def test_marks_on_each_member_round_trip(self, tmp_path):
        import review_state as rs
        data = self._data_for(tmp_path, self.OPINION)
        rows = self._list(data)
        saved = {"schema": rs.SCHEMA, "schema_version": rs.SCHEMA_VERSION,
                 "entries": [{"kind": "cite", "cite_text": d["cite_text"],
                              "para_num": d["para_num"],
                              "occurrence": d["occurrence"],
                              "status": s, "notes": ""}
                             for d, s in zip(rows, ("verified", "flagged"))]}
        got = rs.build_restore(saved, data).state
        assert [got[f"p{d['position']}"]["status"] for d in rows] == [
            "verified", "flagged"]

    def test_single_pinpoint_and_bad_offsets_are_left_alone(self, tmp_path):
        from cite_review import _expand_pin_lists
        single = {"cite_text": "Id. ¶ 7", "position": 0}
        moved = {"cite_text": "Id. ¶¶ 7", "position": 3, "pins": [
            {"value": "7", "kind": "paragraph", "position": 10, "length": 1},
            {"value": "12", "kind": "paragraph", "position": 13, "length": 2}]}
        assert _expand_pin_lists([single, moved], "Some other text entirely") == [
            single, moved]


# ---------------------------------------------------------------------------
# Sites that refuse to be framed
#
# courtlistener.com cannot be shown in the pane. The opinion's text was already
# embedded, but behind a first pane that said only "cannot be displayed inline".
# ---------------------------------------------------------------------------

class TestUnframableSource:
    OPINION = ("[¶1] Georgia agrees that “a hearing officer cannot grant "
               "easements.” In the Interest of Doe, 999 Ga. 501, 503 (2006). "
               "It is “a limit on [the board’s] power to build.” Id. at 504.\n")

    def _entries(self, tmp_path, text=True):
        from cite_check import scan_opinion, source_path, write_source
        if text:
            write_source(source_path("999 Ga. 501", tmp_path),
                         "Opinion. [*503] A hearing officer cannot grant easements. "
                         "[*504] A limit.",
                         {"citation": "999 Ga. 501", "origin": "web-fetch"})
        return _data(_build_html(
            "t", scan_opinion(self.OPINION, sources_dir=str(tmp_path)),
            _split_paragraphs(self.OPINION), "k", self.OPINION))

    def test_entry_carries_text_pin_and_quotation(self, tmp_path):
        full, short = self._entries(tmp_path)
        assert full["iframe_ok"] is False and full["source_key"]
        assert full["url_label"] == "CourtListener"
        assert (full["page_anchor"], short["page_anchor"]) == ("503", "504")
        assert full["quotes"] == ["a hearing officer cannot grant easements"]
        # Split at the bracket; each citation gets only its own quotations.
        assert short["quotes"] == ["power to build", "a limit on"]

    def test_no_embedded_text_no_quotations(self, tmp_path):
        assert [d["quotes"] for d in self._entries(tmp_path, text=False)] == [[], []]

    def test_site_pane_only_when_it_can_show_something(self, tmp_path):
        from cite_check import scan_opinion
        page = _build_html("t", scan_opinion(self.OPINION),
                           _split_paragraphs(self.OPINION), "k", self.OPINION)
        assert "if (d.url && (framable || !haveText)) modes.push" in page


# ---------------------------------------------------------------------------
# U.S. Reports official-print extracts
#
# The bound volumes (vols 579-587) are one 700-1,200 page PDF each; linking
# the whole volume opened the pane at its front matter. _build_us_extracts
# cuts the case's own pages out; _build_html opens them at the pin with the
# draft's quotation highlighted, and the link-out at the same page.
# ---------------------------------------------------------------------------

class TestUSReportsExtracts:
    BV = "https://www.supremecourt.gov/opinions/boundvolumes/584bv.pdf"
    OPINION = (
        "[¶1] The defendant relies on McCoy v. Louisiana, 584 U.S. 414 (2018). "
        "The issue was “whether it is unconstitutional to allow defense "
        "counsel to concede guilt.” Id. at 420. The Court said "
        "“[s]uch an admission blocks the defendant’s right.” "
        "Id. at 428. See id. at 450.\n")

    @staticmethod
    def _extract():
        from usreports_pdf import CaseExtract
        return CaseExtract(volume=584, first_page=414, last_page=439,
                           pdf=None, source_url=TestUSReportsExtracts.BV,
                           source_start=486, n_pages=26,
                           page_map={414 + k: k + 1 for k in range(26)})

    def _cites(self):
        op = self.OPINION
        base = {"cite_type": "us_supreme_court", "jurisdiction": "us",
                "official_pdf_url": self.BV,
                "url": "https://supreme.justia.com/cases/federal/us/584/414"}
        out = [dict(base, cite_text="584 U.S. 414", normalized="584 U.S. 414",
                    position=op.index("584 U.S. 414"))]
        for pin in ("420", "428", "450"):
            text = f"Id. at {pin}" if pin != "450" else f"id. at {pin}"
            out.append(dict(base, cite_text=text,
                            normalized=f"Id. at {pin}", pinpoint=f"at {pin}",
                            pin_page=pin, parent_normalized="584 U.S. 414",
                            cite_type="pin_cite", position=op.index(text)))
        return out

    def _data(self, us_extracts):
        op = self.OPINION
        return _data(_build_html("t", self._cites(), _split_paragraphs(op),
                                 "k", op, us_extracts=us_extracts))

    def test_pin_opens_extract_page_with_quote(self):
        from urllib.parse import unquote
        data = self._data({"584 U.S. 414": {"extract": self._extract(),
                                            "viewer": "x_pdfs/US_584_414.html"}})
        by = {d["cite_text"]: d["official_pdf"] for d in data}
        v420 = unquote(by["Id. at 420"]["viewer"])
        assert v420.startswith("x_pdfs/US_584_414.html#page=7&hl=")
        assert "whether it is unconstitutional" in v420
        # Brackets split the quotation; the altered word is not searched.
        v428 = unquote(by["Id. at 428"]["viewer"])
        assert "#page=15&hl=an admission blocks" in v428
        assert "[s]" not in v428 and "uch an" not in v428
        # The link-out opens the full volume at the same printed page.
        assert by["Id. at 420"]["url"] == self.BV + "#page=492"
        # A bare first cite opens the case's first page, nothing to highlight.
        assert by["584 U.S. 414"]["viewer"].endswith("#page=1")
        assert by["584 U.S. 414"]["url"] == self.BV

    def test_pin_outside_the_case_is_flagged(self):
        data = self._data({"584 U.S. 414": {"extract": self._extract(),
                                            "viewer": "x_pdfs/US_584_414.html"}})
        d = next(x for x in data if x["cite_text"] == "id. at 450")
        assert "not in this case" in d["official_pdf"]["pin_note"]
        assert "414–439" in d["official_pdf"]["pin_note"]
        assert d["official_pdf"]["url"] == self.BV
        assert d["official_pdf"]["viewer"].endswith("#page=1")

    def test_link_pdfs_mode_still_pages_the_link(self):
        data = self._data({"584 U.S. 414": {"extract": self._extract(),
                                            "viewer": None}})
        d = next(x for x in data if x["cite_text"] == "Id. at 428")
        assert d["official_pdf"]["viewer"] is None
        assert d["official_pdf"]["url"] == self.BV + "#page=500"

    def test_without_extract_bound_volume_link_is_unchanged(self):
        data = self._data({})
        d = next(x for x in data if x["cite_text"] == "Id. at 428")
        assert d["official_pdf"]["url"] == self.BV
        assert d["official_pdf"]["viewer"] is None

    def test_page_with_extract_parses(self, tmp_path):
        op = self.OPINION
        html = _build_html("t", self._cites(), _split_paragraphs(op), "k", op,
                           us_extracts={"584 U.S. 414": {
                               "extract": self._extract(),
                               "viewer": "x_pdfs/US_584_414.html"}})
        TestGeneratedJavaScriptParses()._check(html, tmp_path)

    def test_build_us_extracts_writes_one_viewer_per_case(self, tmp_path,
                                                           monkeypatch):
        import cite_review as CR
        calls = []

        def fake_build(vol, first, out_pdf, url=None, cache_dir=None):
            calls.append((vol, first))
            out_pdf.write_bytes(b"%PDF-1.4 fake")
            ex = self._extract()
            ex.pdf = out_pdf
            return ex
        monkeypatch.setattr(CR._usr, "build_extract", fake_build)
        out = tmp_path / "review.html"
        res = CR._build_us_extracts(self._cites(), out)
        assert calls == [(584, 414)]
        assert res["584 U.S. 414"]["viewer"] == "review_pdfs/US_584_414.html"
        assert (tmp_path / "review_pdfs" / "US_584_414.html").is_file()
        res = CR._build_us_extracts(self._cites(), out, link_pdfs=True)
        assert res["584 U.S. 414"]["viewer"] is None


# ---------------------------------------------------------------------------
# govinfo.gov PDFs (Pub. L., Stat., Fed. Reg.)
#
# govinfo refuses framing and CORS, so the pane cannot show its PDFs from
# govinfo.gov. _build_gov_docs downloads them; _build_html opens them in the
# embedded viewer at the pin, or links out when nothing is embedded.
# ---------------------------------------------------------------------------

class TestGovinfoDocs:
    STAT_LINK = "https://www.govinfo.gov/link/statute/124/119?link-type=pdf"
    STAT_PDF = ("https://www.govinfo.gov/content/pkg/STATUTE-124/pdf/"
                "STATUTE-124-Pg119.pdf")
    PLAW_LINK = "https://www.govinfo.gov/link/plaw/111/public/148?link-type=html"
    PLAW_PDF = ("https://www.govinfo.gov/content/pkg/PLAW-111publ148/pdf/"
                "PLAW-111publ148.pdf")
    FR79_PDF = ("https://www.govinfo.gov/content/pkg/FR-1979-10-31/pdf/"
                "FR-1979-10-31.pdf")
    OPINION = (
        "[¶1] The Act, Pub. L. No. 111-148, § 1501, 124 Stat. 119, 242 "
        "(2010), requires coverage. It says an individual “shall for each "
        "month beginning after 2013 ensure” coverage. 124 Stat. at 244. "
        "See id. at 2000.\n\n"
        "[¶2] An older rule is at 44 Fed. Reg. 62,713, 62,734 (1979).\n")

    def _cites(self):
        op = self.OPINION

        def at(text, **kw):
            return dict(kw, cite_text=text, position=op.index(text))
        stat = {"cite_type": "session_law", "jurisdiction": "us",
                "url": self.STAT_LINK}
        return [
            at("Pub. L. No. 111-148, § 1501", cite_type="session_law",
               jurisdiction="us", url=self.PLAW_LINK,
               normalized="Pub. L. No. 111-148", pinpoint="§ 1501"),
            at("124 Stat. 119, 242", normalized="124 Stat. 119",
               pinpoint="at 242", **stat),
            at("124 Stat. at 244", normalized="124 Stat. at 244",
               pinpoint="at 244", pin_page="244",
               parent_normalized="124 Stat. 119",
               **dict(stat, cite_type="pin_cite")),
            at("id. at 2000", normalized="id. at 2000", pinpoint="at 2000",
               pin_page="2000", parent_normalized="124 Stat. 119",
               **dict(stat, cite_type="pin_cite")),
            at("44 Fed. Reg. 62,713, 62,734", cite_type="regulation",
               jurisdiction="us", normalized="44 Fed. Reg. 62,713",
               pinpoint="at 62,734",
               url="https://www.govinfo.gov/link/fr/44/62713?link-type=pdf"),
        ]

    def _docs(self, viewers=True):
        from govinfo_pdf import GovDoc
        stat = GovDoc(kind="statute", source_url=self.STAT_PDF, start=1,
                      first_page=119, n_pages=906)
        plaw = GovDoc(kind="plaw", source_url=self.PLAW_PDF, start=1,
                      n_pages=4, page_texts=["Sec. 1501. contents", "x",
                                             "SEC. 1501. REQUIREMENT", "y"])
        fr = GovDoc(kind="fr", source_url=self.FR79_PDF, start=1,
                    first_page=62713, whole_issue=True)
        v = (lambda name: f"x_pdfs/{name}.html") if viewers else (lambda n: None)
        return {"124 Stat. 119": {"doc": stat, "viewer": v("GOV_124_Stat_119")},
                "Pub. L. No. 111-148": {"doc": plaw,
                                        "viewer": v("GOV_Pub_L_No_111_148")},
                "44 Fed. Reg. 62,713": {"doc": fr, "viewer": None}}

    def _data(self, gov_docs):
        op = self.OPINION
        data = _data(_build_html("t", self._cites(), _split_paragraphs(op),
                                 "k", op, gov_docs=gov_docs))
        return {d["cite_text"]: d["official_pdf"] for d in data}

    def test_pins_open_the_embedded_pdf_at_their_page(self):
        from urllib.parse import unquote
        by = self._data(self._docs())
        assert by["124 Stat. 119, 242"]["viewer"] == \
            "x_pdfs/GOV_124_Stat_119.html#page=124"
        assert by["124 Stat. 119, 242"]["url"] == self.STAT_PDF + "#page=124"
        assert by["124 Stat. 119, 242"]["badge"] == "official"
        v244 = unquote(by["124 Stat. at 244"]["viewer"])
        assert v244.startswith("x_pdfs/GOV_124_Stat_119.html#page=126&hl=")
        assert "shall for each month" in v244

    def test_public_law_section_pin_finds_its_heading(self):
        d = self._data(self._docs())["Pub. L. No. 111-148, § 1501"]
        assert d["viewer"] == "x_pdfs/GOV_Pub_L_No_111_148.html#page=3"
        assert d["url"] == self.PLAW_PDF + "#page=3"
        assert d["pin_note"] is None

    def test_pin_outside_the_document_is_flagged(self):
        d = self._data(self._docs())["id. at 2000"]
        assert "not in this document" in d["pin_note"]
        assert "119–1024" in d["pin_note"]
        assert d["viewer"] == "x_pdfs/GOV_124_Stat_119.html#page=1"

    def test_whole_issue_links_out_with_a_note(self):
        d = self._data(self._docs())["44 Fed. Reg. 62,713, 62,734"]
        assert d["viewer"] is None and d["no_frame"] is True
        assert d["url"] == self.FR79_PDF
        assert "62,734" in d["pin_note"]

    def test_link_pdfs_mode_still_pages_the_link(self):
        d = self._data(self._docs(viewers=False))["124 Stat. at 244"]
        assert d["viewer"] is None and d["no_frame"] is True
        assert d["url"] == self.STAT_PDF + "#page=126"

    def test_without_doc_the_plain_link_remains(self):
        by = self._data({})
        assert by["124 Stat. 119, 242"] is None

    def test_page_with_gov_docs_parses(self, tmp_path):
        op = self.OPINION
        html = _build_html("t", self._cites(), _split_paragraphs(op), "k", op,
                           gov_docs=self._docs())
        TestGeneratedJavaScriptParses()._check(html, tmp_path)

    def test_build_gov_docs_writes_one_viewer_per_authority(self, tmp_path,
                                                             monkeypatch):
        import cite_review as CR
        from govinfo_pdf import GovDoc
        calls = []
        pdf = tmp_path / "s.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")

        def fake_build(url, cache_dir=None, download=True):
            calls.append((url, download))
            return GovDoc(kind="statute", source_url=self.STAT_PDF, start=1,
                          first_page=119, n_pages=906,
                          pdf=pdf if download else None)
        monkeypatch.setattr(CR._gov, "build", fake_build)
        cites = [c for c in self._cites() if "Stat" in c["cite_text"]
                 or c["cite_text"].startswith("id.")]
        out = tmp_path / "review.html"
        res = CR._build_gov_docs(cites, out)
        assert calls == [(self.STAT_LINK, True)]
        assert res["124 Stat. 119"]["viewer"] == \
            "review_pdfs/GOV_124_Stat_119.html"
        assert (tmp_path / "review_pdfs" / "GOV_124_Stat_119.html").is_file()
        calls.clear()
        res = CR._build_gov_docs(cites, out, link_pdfs=True)
        assert calls == [(self.STAT_LINK, False)]
        assert res["124 Stat. 119"]["viewer"] is None


class TestDraftQuoteTerms:
    def test_quotes_since_previous_cite_longest_first(self):
        from cite_review import _draft_quote_terms
        text = ("A “different quote here” X, 1 U.S. 1. The "
                "“lawyer’s province” and “reserved for the "
                "client.” Id. at 2.")
        start = text.index("1 U.S. 1") + len("1 U.S. 1")
        terms = _draft_quote_terms(text, start, text.index("Id. at 2"))
        assert terms.split("||") == ["reserved for the client",
                                     "lawyer’s province"]

    def test_long_quote_gets_opening_words_fallback(self):
        from cite_review import _draft_quote_terms
        q = "one two three four five six seven eight nine ten"
        terms = _draft_quote_terms(f"“{q}”", 0, len(q) + 2)
        assert terms.split("||") == [q, "one two three four five six"]

    def test_no_quotes(self):
        from cite_review import _draft_quote_terms
        assert _draft_quote_terms("No quotation here.", 0, 18) == ""


class TestViewerNormalizer:
    """The PDF.js viewer's matcher, run under node. It must fold the official
    print's artifacts the same way on both sides of a comparison."""

    @staticmethod
    def _norm(strings):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not on PATH")
        from cite_review import _pdfjs_viewer_template
        page = _pdfjs_viewer_template()
        start = page.index("function normWithMap(")
        end = page.index("// Find a candidate in normalized text.")
        js = (page[start:end] + "\nconsole.log(JSON.stringify("
              + json.dumps(strings) + ".map(norm)));")
        r = subprocess.run([node, "-e", js], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    def test_line_end_hyphen_item_joins_the_word(self):
        # PDF.js text items joined with spaces: "de", "-", "" (EOL), "fense."
        hay, needle = self._norm(["his own de -  fense.", "his own defense."])
        assert hay == needle

    def test_ligature_damage_meets_the_draft(self):
        a, b, c, d = self._norm(["frst confict testifed", "first conflict testified",
                                 "diffcult", "difficult"])
        assert a == b and c == d

    def test_soft_hyphen_and_compounds(self):
        a, b, c = self._norm(["funda­ mental", "fundamental",
                              "self-incrimination"])
        assert a == b
        assert c == self._norm(["self- incrimination"])[0]

    def test_quotes_and_spaces_fold(self):
        a, b = self._norm(["“defendant’s”  choice",
                           '"defendant\'s" choice'])
        assert a == b

    def test_map_points_back_into_the_original(self):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not on PATH")
        from cite_review import _pdfjs_viewer_template
        page = _pdfjs_viewer_template()
        js = (page[page.index("function normWithMap("):
                   page.index("// Find a candidate in normalized text.")]
              + "\nconst s = 'own de -  fense. And';"
              + "\nconst r = normWithMap(s);"
              + "\nconst at = r.out.indexOf('defense');"
              + "\nconsole.log(JSON.stringify([s.slice(r.map[at], "
              + "r.map[at + 6] + 1), r.out.length === r.map.length]));")
        out = subprocess.run([node, "-e", js], capture_output=True,
                             text=True)
        assert json.loads(out.stdout) == ["de -  fense", True]
