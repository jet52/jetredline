"""Tests for parallel_check.py — parallel-citation consistency."""

import pytest

from parallel_check import (
    SourceUnavailable,
    CONSISTENT,
    MISMATCH,
    NOT_FOUND,
    UNVERIFIED,
    Resolver,
    build_groups,
    check_citations,
    check_group,
    fold,
)


def ent(norm, parallel=None, **kw):
    d = {"normalized": norm, "cite_type": kw.pop("cite_type", "case")}
    if parallel:
        d["parallel_cite"] = parallel
    d.update(kw)
    return d


class FakeResolver(Resolver):
    """Table-driven resolver. ``claimed`` is the authority boundary."""

    def __init__(self, name, claimed, table):
        self.name = name
        self._claimed = {fold(c) for c in claimed}
        self._table = {fold(k): v for k, v in table.items()}
        self.calls = []

    def claims(self, cite):
        return fold(cite) in self._claimed

    def lookup(self, cite):
        self.calls.append(cite)
        return self._table.get(fold(cite))


WHALEN = {"case_name": "Whalen v. United States",
          "citations": ["445 U.S. 684", "100 S. Ct. 1432", "63 L. Ed. 2d 715"]}
PAYTON = {"case_name": "Payton v. New York",
          "citations": ["445 U.S. 573", "100 S. Ct. 1371", "63 L. Ed. 2d 639"]}


# ---------------------------------------------------------------------------
# fold / grouping
# ---------------------------------------------------------------------------

class TestFold:
    def test_spacing_and_case_ignored(self):
        assert fold("100 S. Ct. 1432") == fold("100 S.Ct. 1432") == fold("100 s ct 1432")

    def test_distinct_cites_differ(self):
        assert fold("100 S. Ct. 1432") != fold("100 S. Ct. 1371")


class TestBuildGroups:
    def test_transitive_closure_over_pairwise_links(self):
        # jetcite records only parallel_cites[0], so a trio arrives as a chain
        ents = [ent("445 U.S. 684", "100 S. Ct. 1371"),
                ent("100 S. Ct. 1371", "445 U.S. 684"),
                ent("63 L. Ed. 2d 639", "100 S. Ct. 1371")]
        groups = build_groups(ents)
        assert len(groups) == 1
        assert set(groups[0]) == {"445 U.S. 684", "100 S. Ct. 1371",
                                  "63 L. Ed. 2d 639"}

    def test_singletons_are_not_groups(self):
        assert build_groups([ent("543 N.W.2d 491")]) == []

    def test_repeats_and_pins_excluded(self):
        ents = [ent("2024 ND 156", "10 N.W.3d 500"),
                ent("10 N.W.3d 500", "2024 ND 156"),
                ent("2024 ND 156", "10 N.W.3d 500", is_repeat=True),
                ent("2024 ND 156", "10 N.W.3d 500", cite_type="pin_cite")]
        groups = build_groups(ents)
        assert len(groups) == 1
        assert sorted(groups[0]) == ["10 N.W.3d 500", "2024 ND 156"]

    def test_pin_page_between_members_still_groups_all_three(self):
        # End to end through the scanner: a pin page sits between the first
        # reporter and its parallels. jetcite once stopped the parallel chain
        # at the pin, leaving U.S. unlinked from S. Ct. and L. Ed. 2d.
        from unittest.mock import patch
        from cite_check import scan_opinion
        text = ("[¶1] See Whalen v. United States, 445 U.S. 684, 691, "
                "100 S. Ct. 1432, 63 L. Ed. 2d 715 (1980).\n")
        with patch("jetcite.scanner.resolve_nd_opinion_urls"):
            groups = build_groups(scan_opinion(text))
        assert len(groups) == 1
        assert set(groups[0]) == {"445 U.S. 684", "100 S. Ct. 1432",
                                  "63 L. Ed. 2d 715"}

    def test_two_independent_groups(self):
        ents = [ent("445 U.S. 684", "100 S. Ct. 1432"),
                ent("100 S. Ct. 1432", "445 U.S. 684"),
                ent("2020 ND 30", "938 N.W.2d 897"),
                ent("938 N.W.2d 897", "2020 ND 30")]
        assert len(build_groups(ents)) == 2


# ---------------------------------------------------------------------------
# verdicts
# ---------------------------------------------------------------------------

class TestCheckGroup:
    def _fed(self, table):
        return FakeResolver("CourtListener",
                            ["445 U.S. 684", "100 S. Ct. 1432", "100 S. Ct. 1371",
                             "63 L. Ed. 2d 715", "63 L. Ed. 2d 639",
                             "100 S. Ct. 999999"],
                            table)

    def test_consistent_group_collapses(self):
        r = self._fed({"445 U.S. 684": WHALEN, "100 S. Ct. 1432": WHALEN})
        v = check_group(["445 U.S. 684", "100 S. Ct. 1432"], [r])
        assert v.status == CONSISTENT
        assert not v.blocks_collapse
        assert v.case_name == "Whalen v. United States"

    def test_wrong_parallel_is_mismatch_and_blocks(self):
        r = self._fed({"445 U.S. 684": WHALEN, "100 S. Ct. 1371": PAYTON})
        v = check_group(["445 U.S. 684", "100 S. Ct. 1371"], [r])
        assert v.status == MISMATCH
        assert v.blocks_collapse
        assert "Payton" in v.detail and "Whalen" in v.detail

    def test_bogus_page_conflicts_with_recorded_cite_of_same_series(self):
        # 999999 resolves to nothing, but Whalen's record carries a S. Ct.
        # cite — so the source does speak to this series, and it differs.
        r = self._fed({"445 U.S. 684": WHALEN})
        v = check_group(["445 U.S. 684", "100 S. Ct. 999999"], [r])
        assert v.status == MISMATCH
        assert v.blocks_collapse
        assert "100 S. Ct. 1432" in v.detail   # names the correct cite

    def test_no_resolver_is_unverified_and_collapses(self):
        v = check_group(["2020 ND 30", "938 N.W.2d 897"], [])
        assert v.status == UNVERIFIED
        assert not v.blocks_collapse

    def test_member_only_in_anchor_set_is_confirmed_without_lookup(self):
        # 63 L. Ed. 2d 715 is in Whalen's citation set, so it needs no call
        r = self._fed({"445 U.S. 684": WHALEN})
        v = check_group(["445 U.S. 684", "63 L. Ed. 2d 715"], [r])
        assert v.status == CONSISTENT
        assert "63 L. Ed. 2d 715" not in r.calls

    def test_anchor_falls_through_to_a_resolvable_member(self):
        # first member unresolvable, second anchors the group
        r = self._fed({"100 S. Ct. 1432": WHALEN})
        v = check_group(["445 U.S. 684", "100 S. Ct. 1432"], [r])
        assert v.status == CONSISTENT


class TestAuthorityBoundary:
    """A source may only produce a negative for reporters it claims."""

    def test_non_claiming_source_silence_is_unverified_not_mismatch(self):
        # CourtListener does not claim ND reporters. Its silence about
        # 938 N.W.2d 897 must never read as "wrong".
        cl = FakeResolver("CourtListener", ["445 U.S. 684"], {})
        v = check_group(["2020 ND 30", "938 N.W.2d 897"], [cl])
        assert v.status == UNVERIFIED
        assert not v.blocks_collapse

    def test_recorded_rival_in_same_series_is_a_conflict(self):
        # The corpus records 938 N.W.2d 897 for this case; the draft says 879.
        nd = FakeResolver("the ND corpus", ["2020 ND 30", "938 N.W.2d 879"],
                          {"2020 ND 30": {"case_name": "State v. Thomas",
                                          "citations": ["2020 ND 30",
                                                        "938 N.W.2d 897"]}})
        v = check_group(["2020 ND 30", "938 N.W.2d 879"], [nd])
        assert v.status == MISMATCH
        assert v.blocks_collapse
        assert "938 N.W.2d 897" in v.detail

    def test_corpus_gap_in_a_series_is_not_a_finding(self):
        # Regression: a recent ND opinion whose N.W.3d assignment the corpus
        # has not recorded. Absence of the series is a gap, not evidence that
        # the draft's parallel is wrong.
        nd = FakeResolver("the ND corpus", ["2024 ND 156", "10 N.W.3d 500"],
                          {"2024 ND 156": {"case_name": "Fiebiger v. Anderson",
                                           "citations": ["2024 ND 156"]}})
        v = check_group(["2024 ND 156", "10 N.W.3d 500"], [nd])
        assert v.status == UNVERIFIED
        assert not v.blocks_collapse
        assert "no nw cite recorded" in v.detail

    def test_group_with_no_resolvable_member_but_claiming_source(self):
        nd = FakeResolver("the ND corpus", ["2099 ND 1", "999 N.W.3d 1"], {})
        v = check_group(["2099 ND 1", "999 N.W.3d 1"], [nd])
        assert v.status == NOT_FOUND
        assert v.blocks_collapse

    def test_nd_group_uses_nd_resolver_not_courtlistener(self):
        nd = FakeResolver("the ND corpus", ["2020 ND 30", "938 N.W.2d 897"],
                          {"2020 ND 30": {"case_name": "State v. Thomas",
                                          "citations": ["2020 ND 30",
                                                        "938 N.W.2d 897"]}})
        cl = FakeResolver("CourtListener", ["2020 ND 30"],
                          {"2020 ND 30": {"case_name": "State v. Thomas",
                                          "citations": ["2020 ND 30"]}})
        v = check_group(["2020 ND 30", "938 N.W.2d 897"], [nd, cl])
        assert v.status == CONSISTENT
        assert cl.calls == []          # ND resolver claimed it first


class TestCheckCitations:
    def test_every_member_maps_to_its_group_verdict(self):
        r = FakeResolver("CourtListener",
                         ["445 U.S. 684", "100 S. Ct. 1371"],
                         {"445 U.S. 684": WHALEN, "100 S. Ct. 1371": PAYTON})
        ents = [ent("445 U.S. 684", "100 S. Ct. 1371"),
                ent("100 S. Ct. 1371", "445 U.S. 684")]
        verdicts = check_citations(ents, [r])
        assert verdicts[fold("445 U.S. 684")].status == MISMATCH
        assert verdicts[fold("100 S. Ct. 1371")] is verdicts[fold("445 U.S. 684")]

    def test_lookups_are_cached_across_groups(self):
        r = FakeResolver("CourtListener",
                         ["445 U.S. 684", "100 S. Ct. 1432"],
                         {"445 U.S. 684": WHALEN, "100 S. Ct. 1432": WHALEN})
        ents = [ent("445 U.S. 684", "100 S. Ct. 1432"),
                ent("100 S. Ct. 1432", "445 U.S. 684")]
        check_citations(ents, [r])
        assert r.calls.count("445 U.S. 684") == 1


# ---------------------------------------------------------------------------
# Regression: parallel cycle in the collapse (pre-existing hang)
# ---------------------------------------------------------------------------

class TestAliasCycle:
    """A S. Ct./L. Ed. pair naming each other looped forever in
    _dedup_parallel_citations, and would have dropped both — deleting the
    authority from review. Reproduced by a pin page breaking the U.S. link:
    "445 U.S. 684, 691, 100 S. Ct. 1371, 63 L. Ed. 2d 715".
    """

    CYCLE = [
        {"normalized": "100 S. Ct. 1371", "cite_type": "federal_reporter",
         "cite_text": "100 S. Ct. 1371", "parallel_cite": "63 L. Ed. 2d 715"},
        {"normalized": "63 L. Ed. 2d 715", "cite_type": "federal_reporter",
         "cite_text": "63 L. Ed. 2d 715", "parallel_cite": "100 S. Ct. 1371"},
    ]

    def test_terminates(self):
        from cite_review import _dedup_parallel_citations
        kept, alias = _dedup_parallel_citations([dict(c) for c in self.CYCLE])
        assert isinstance(kept, list)   # reaching here at all is the assertion

    def test_authority_survives_the_collapse(self):
        from cite_review import _dedup_parallel_citations
        kept, alias = _dedup_parallel_citations([dict(c) for c in self.CYCLE])
        assert len(kept) == 1, "collapsing a cycle must not delete the authority"
        assert kept[0]["normalized"] == "100 S. Ct. 1371"   # first in document order

    def test_dropped_member_aliases_to_the_elected_lead(self):
        from cite_review import _dedup_parallel_citations
        _kept, alias = _dedup_parallel_citations([dict(c) for c in self.CYCLE])
        assert alias.get("63 L. Ed. 2d 715") == "100 S. Ct. 1371"
        assert "100 S. Ct. 1371" not in alias   # the lead aliases to nothing

    def test_flagged_cycle_keeps_both_rows(self):
        from cite_review import _dedup_parallel_citations
        from parallel_check import MISMATCH, Verdict
        v = Verdict(MISMATCH, ["100 S. Ct. 1371", "63 L. Ed. 2d 715"],
                    detail="different cases")
        verdicts = {fold(m): v for m in v.members}
        kept, _alias = _dedup_parallel_citations(
            [dict(c) for c in self.CYCLE], verdicts)
        assert len(kept) == 2
        assert all(c["parallel_status"] == MISMATCH for c in kept)


# ---------------------------------------------------------------------------
# Out-of-state pairs: CourtListener may confirm, and may never deny
# ---------------------------------------------------------------------------

class Corroborator(FakeResolver):
    """Claims nothing; corroborates whatever is in ``scope``."""

    def __init__(self, name, scope, table):
        super().__init__(name, claimed=[], table=table)
        self._scope = {fold(c) for c in scope}

    def corroborates(self, cite):
        return fold(cite) in self._scope


ILL = {"case_name": "People v. Doe",
       "citations": ["174 Ill. 2d 433", "675 N.E.2d 89"]}


class TestCorroboration:
    PAIR = ["174 Ill. 2d 433", "675 N.E.2d 89"]

    def test_pair_listed_together_is_consistent(self):
        cl = Corroborator("CourtListener", self.PAIR, {"675 N.E.2d 89": ILL})
        v = check_group(self.PAIR, [cl])
        assert v.status == CONSISTENT
        assert v.source == "CourtListener"
        assert "not the official source" in v.detail
        assert v.case_name == "People v. Doe"

    def test_silence_stays_unverified(self):
        cl = Corroborator("CourtListener", self.PAIR, {})
        v = check_group(self.PAIR, [cl])
        assert v.status == UNVERIFIED
        assert "does not list them together" in v.detail

    def test_two_records_that_do_not_overlap_are_not_a_mismatch(self):
        # CourtListener holds many state cases as one record per reporter.
        cl = Corroborator("CourtListener", self.PAIR, {
            "174 Ill. 2d 433": {"case_name": "People v. Doe",
                                "citations": ["174 Ill. 2d 433"]},
            "675 N.E.2d 89": {"case_name": "People v. Doe (N.E.)",
                              "citations": ["675 N.E.2d 89"]}})
        assert check_group(self.PAIR, [cl]).status == UNVERIFIED

    def test_no_corroborating_source_keeps_the_old_wording(self):
        v = check_group(self.PAIR, [])
        assert v.status == UNVERIFIED
        assert v.detail == "no source available for these reporters"

    def test_unclaimed_member_beside_an_authoritative_anchor(self):
        fed = FakeResolver("CourtListener", ["445 U.S. 684"],
                           {"445 U.S. 684": WHALEN})
        cl = Corroborator("CL", ["27 Fla. L. Weekly 100"], {
            "27 Fla. L. Weekly 100": {"case_name": "Whalen",
                                      "citations": ["445 U.S. 684",
                                                    "27 Fla. L. Weekly 100"]}})
        v = check_group(["445 U.S. 684", "27 Fla. L. Weekly 100"], [fed, cl])
        assert v.status == CONSISTENT
        assert "27 Fla. L. Weekly 100" in v.confirmed

    def test_real_resolver_scope(self):
        from parallel_check import CourtListenerResolver
        r = CourtListenerResolver()
        for cite in ("174 Ill. 2d 433", "675 N.E.2d 89", "162 N.E. 99",
                     "45 P.3d 1000", "248 N.Y. 339"):
            assert r.corroborates(cite) and not r.claims(cite), cite
        for cite in ("445 U.S. 684", "410 F.3d 438", "2020 ND 30",
                     "938 N.W.2d 897", "N.D.C.C. § 1-02-02", "Rule 60"):
            assert not r.corroborates(cite), cite


# ---------------------------------------------------------------------------
# A source that could not be asked is silence, never "not found"
# ---------------------------------------------------------------------------

class Refusing(FakeResolver):
    def lookup(self, cite):
        self.calls.append(cite)
        raise SourceUnavailable("HTTP 401: an API token is required")


class TestSourceUnavailable:
    TRIO = ["445 U.S. 684", "100 S. Ct. 1432", "63 L. Ed. 2d 715"]

    def test_refused_source_is_unverified_with_the_reason(self):
        cl = Refusing("CourtListener", self.TRIO, {})
        v = check_group(self.TRIO, [cl])
        assert v.status == UNVERIFIED
        assert not v.blocks_collapse
        assert "CourtListener unavailable: HTTP 401" in v.detail

    def test_asked_and_absent_is_still_not_found(self):
        cl = FakeResolver("CourtListener", self.TRIO, {})
        assert check_group(self.TRIO, [cl]).status == NOT_FOUND

    def test_nd_anchor_survives_a_refused_second_source(self):
        nd = FakeResolver("ndlaw", ["2020 ND 30", "938 N.W.2d 897"], {
            "2020 ND 30": {"case_name": "State v. Doe",
                           "citations": ["2020 ND 30", "938 N.W.2d 897"]}})
        cl = Refusing("CourtListener", ["445 U.S. 684"], {})
        v = check_group(["2020 ND 30", "938 N.W.2d 897"], [nd, cl])
        assert v.status == CONSISTENT

    def test_real_resolver_raises_on_401_and_then_stops_asking(self, monkeypatch):
        import urllib.error
        import parallel_check as P
        calls = []

        def refuse(req, timeout=None):
            calls.append(req)
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

        monkeypatch.setattr(P.urllib.request, "urlopen", refuse)
        monkeypatch.delenv("COURTLISTENER_TOKEN", raising=False)
        monkeypatch.delenv("COURTLISTENER_API_KEY", raising=False)
        r = P.CourtListenerResolver()
        for _ in range(3):
            with pytest.raises(SourceUnavailable, match="API token is required"):
                r.lookup("445 U.S. 684")
        assert len(calls) == 1
        v = check_group(self.TRIO, [P.CourtListenerResolver()])
        assert v.status == UNVERIFIED and "set COURTLISTENER_TOKEN" in v.detail

    def test_token_is_sent_when_set(self, monkeypatch):
        import io
        import parallel_check as P
        seen = {}

        def answer(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            return io.BytesIO(b'{"count": 1, "results": [{"caseName": "Whalen",'
                              b' "citation": ["445 U.S. 684", "100 S. Ct. 1432"]}]}')

        monkeypatch.setattr(P.urllib.request, "urlopen", answer)
        monkeypatch.setenv("COURTLISTENER_TOKEN", "test-token-value")
        rec = P.CourtListenerResolver().lookup("445 U.S. 684")
        assert seen["auth"] == "Token test-token-value"
        assert rec["citations"] == ["445 U.S. 684", "100 S. Ct. 1432"]
