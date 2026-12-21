"""Data model for parsed citations and URL sources."""

from dataclasses import dataclass, field
from enum import Enum


class CitationType(Enum):
    CASE = "case"
    STATUTE = "statute"
    CONSTITUTION = "constitution"
    COURT_RULE = "court_rule"
    REGULATION = "regulation"
    SESSION_LAW = "session_law"
    JURY_INSTRUCTION = "jury_instruction"


@dataclass
class Source:
    name: str
    url: str
    verified: bool | None = None
    anchor: str | None = None
    # Set when this source did not belong to the citation that carries it, but
    # was merged in from a parallel member -- the normalized form of the cite
    # it actually addresses. A URL built from "2025 ND 228" and attached to
    # "29 N.W.3d 885" resolves that pairing only because the document under
    # review asserted it, so anything fetched through it confirms the
    # assertion, never the pairing. See _merge_parallel_sources in scanner.py.
    via_parallel: str | None = None


@dataclass(frozen=True)
class Pin:
    """One member of a pinpoint list ("¶¶ 7, 12"). See pin_lists.py."""
    value: str      # "12" or "12-15", as printed
    kind: str       # "paragraph" or "page"
    position: int   # offset of value, in the text Citation.position indexes
    length: int     # characters value occupies there

    def to_dict(self) -> dict:
        return {"value": self.value, "kind": self.kind,
                "position": self.position, "length": self.length}


@dataclass
class Citation:
    raw_text: str
    cite_type: CitationType
    jurisdiction: str
    normalized: str
    components: dict = field(default_factory=dict)
    pinpoint: str | None = None
    sources: list[Source] = field(default_factory=list)
    position: int = 0  # character offset in source text
    parallel_cites: list[str] = field(default_factory=list)  # normalized forms of parallel citations
    # Cites the source appears to have meant as parallels but did not punctuate
    # that way: "State v. Albertson, 20 N.D. 512; 128 N.W. 1122", where a
    # semicolon — the separator between *different* authorities — stands where
    # a comma belongs. Recorded, never asserted: parallel_cites stays empty and
    # no sources or case name are merged, so nothing downstream treats the
    # guess as a link. Same statute as the court's own typos: preserve what was
    # written, point at what was meant, let the reader decide.
    suspected_parallel_cites: list[str] = field(default_factory=list)
    antecedent_name: str | None = None  # best-effort case name governing the cite (heuristic; may be None)
    is_pin_cite: bool = False  # short-form back-reference ("512 F.3d at 363", "Id. ¶ 14")
    is_repeat: bool = False  # full-form cite (any type) whose normalized form appeared earlier in the document
    parent_normalized: str | None = None  # normalized form of the resolved parent full cite; None = unresolved
    # Every pinpoint, when the citation lists more than one ("¶¶ 7, 12"; "477,
    # 480"); empty otherwise. pinpoint, pin_page, and pin_paragraph keep the first.
    pins: list[Pin] = field(default_factory=list)
    pin_page: str | None = None  # page pinpoint of a pin cite ("363" or "363-65")
    pin_paragraph: str | None = None  # paragraph pinpoint of a pin cite ("12" or "12-15")
    # ND style defect: this reporter cite is the parallel half of a ND
    # public-domain cite AND carries a page pin cite. The ND Supreme Court's
    # Redbook supplement gives the reporter's first page only in such a pair —
    # the ¶ is the pinpoint — so "1997 ND 231, ¶ 10, 571 N.W.2d 358, 360" is
    # improper. Set by the scanner, which sees the surrounding text.
    improper_parallel_pincite: bool = False
    # The URL a reader should click (jetcite.links): the ndlaw.org resolver
    # link when the caller prefers ndlaw.org and it covers this authority,
    # else the primary URL. Never fetched; sources[0] stays the fetch URL.
    link_url: str | None = None
    # The same link, valid wherever raw_text appears: carries a pinpoint only
    # when raw_text itself does. For consumers that map text -> URL.
    text_link_url: str | None = None

    def to_dict(self) -> dict:
        """Convert to a plain dictionary suitable for JSON serialization."""
        d: dict = {
            "raw_text": self.raw_text,
            "cite_type": self.cite_type.value,
            "jurisdiction": self.jurisdiction,
            "normalized": self.normalized,
        }
        if self.pinpoint:
            d["pinpoint"] = self.pinpoint
        if self.pins:
            d["pins"] = [p.to_dict() for p in self.pins]
        if self.parallel_cites:
            d["parallel_cites"] = self.parallel_cites
        if self.suspected_parallel_cites:
            d["suspected_parallel_cites"] = self.suspected_parallel_cites
        if self.improper_parallel_pincite:
            d["improper_parallel_pincite"] = True
        if self.antecedent_name:
            d["antecedent_name"] = self.antecedent_name
        if self.is_repeat:
            d["is_repeat"] = True
            d["parent_normalized"] = self.parent_normalized
        if self.is_pin_cite:
            d["is_pin_cite"] = True
            d["parent_normalized"] = self.parent_normalized
            if self.pin_page:
                d["pin_page"] = self.pin_page
            if self.pin_paragraph:
                d["pin_paragraph"] = self.pin_paragraph
        if self.link_url:
            d["link_url"] = self.link_url
        if self.text_link_url:
            d["text_link_url"] = self.text_link_url
        d["sources"] = [
            {"name": s.name, "url": s.url}
            | ({"verified": s.verified} if s.verified is not None else {})
            for s in self.sources
        ]
        return d
