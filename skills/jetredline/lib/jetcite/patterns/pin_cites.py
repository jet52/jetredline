"""Bluebook pin-cite short-form patterns (back-references to earlier full cites).

Captures the short forms the full-cite matchers deliberately refuse to match
(so they can't truncate — see TODO.md "Federal/Regional reporter citations
split on the volume 'd' suffix"):

  Shape 1 — reporter pin:        512 F.3d at 363; 387 So. 3d at 188;
                                 2024 ND 156 at ¶ 12
  Shape 2 — name + reporter pin: Harlow, 512 F.3d at 363 (the reporter pattern
                                 matches; the name comes from
                                 casename.extract_antecedent_name in scanner)
  Shape 3 — bare-name pin:       Harlow at 363; Whitcomb, ¶ 12
  Id. forms:                     Id.; Id. at 363; id. ¶ 14; *Id.* at 5
  Rule pins:                     Rule 60(b) (bare — attributed to a rule
                                 set by the marker ladder in scanner)

Matching alone does not make a citation entry: candidates carry
``is_pin_cite=True`` and are linked to their parent full cite by
``scanner._resolve_pin_cites``, which drops unresolvable bare-name candidates
(false-positive control) and keeps unresolvable explicit pin syntax as
warnings. ``scan_text`` only surfaces them when called with
``include_pin_cites=True``.
"""

import re

from jetcite.casename import _NOT_A_NAME, _SIGNALS
from jetcite.models import Citation, CitationType
from jetcite.patterns import register
from jetcite.patterns.base import BaseMatcher
from jetcite.patterns.regional import STATE_REPORTER_PIN, normalize_state_reporter

_PAGE = r"(\d+(?:\s*[-–]\s*\d+)?)"
# A page that may carry thousands commas: the Federal Register runs past
# 10,000 pages a volume ("81 Fed. Reg. at 31,380"; "Id. at 31,380"). The
# comma must be followed directly by three digits, so "at 12, 15" stays 12.
_CPAGE = r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\s*[-–]\s*\d+(?:,\d{3})*)?)(?![\d,]\d)"
_PARA = r"¶¶?\s*(\d+(?:\s*[-–]\s*\d+)?)"

# Shape 1 — reporter pins. Every pattern requires a reporter token before
# "at", so prose like "argued at 363" cannot anchor, and a full cite like
# "512 F.3d 210" (bare page, no "at") cannot match.
_FED_PIN = re.compile(r"\b(\d+)\s+F\.\s?(2d|3d|4th)\s+at\s+" + _PAGE)
_F_SUPP_PIN = re.compile(r"\b(\d+)\s+F\.\s?Supp\.(?:\s?(2d|3d))?\s+at\s+" + _PAGE)
_US_PIN = re.compile(r"\b(\d+)\s+U\.\s?S\.\s+at\s+" + _PAGE)
_S_CT_PIN = re.compile(r"\b(\d+)\s+S\.\s?Ct\.\s+at\s+" + _PAGE)
# Two-letter reporters tolerate West's spaced house style ("N. W. 2d at 100");
# _normalize_regional compacts the captured reporter.
# Statutes at Large and Federal Register short forms. Not cases: the pins
# carry the full cite's type and its components["series"].
_STAT_PIN = re.compile(r"\b(\d{1,3}A?)\s+Stat\.?\s+at\s+" + _CPAGE)
_FR_PIN = re.compile(
    r"\b(\d{1,3})\s+(?:Fed\.\s?Reg\.|FR|F\.\s?R\.(?!\s?D\b))\s+at\s+" + _CPAGE)
_REGIONAL_PIN = re.compile(
    r"\b(\d+)\s+(N\.\s?W\.|N\.\s?E\.|S\.\s?E\.|S\.\s?W\.|So\.|A\.|P\.)\s?([23]d)?\s+at\s+" + _PAGE
)

# Official state reporters: "999 Ill. App. 3d at 508", "999 Neb. at 505".
_STATE_PIN = re.compile(
    r"\b(\d+)\s+(" + STATE_REPORTER_PIN + r")\s+at\s+" + _PAGE)

# Neutral "at ¶" short form. The full-cite pattern in neutral.py also accepts
# "at ¶" now; this candidate matters when the same cite appeared earlier and
# dedup swallows the second full match — the pin entry preserves its pinpoint.
_ND_AT_PIN = re.compile(r"\b([12]\d{3})\s+ND(\s+App)?\s+(\d{1,3})\s+at\s+" + _PARA)

# Shape 3 — bare-name candidates. One or two capitalized words (no digits —
# keeps reporter fragments like "F.3d" from qualifying) followed by an
# explicit pin. These are CANDIDATES ONLY: the scanner drops any whose name
# does not resolve against a full cite earlier in the document.
_NAME = r"[A-Z][A-Za-z.'’\-]{2,}(?:\s+[A-Z][A-Za-z.'’\-]+)?"
_NAME_AT_PIN = re.compile(rf"\b({_NAME}),?\s+at\s+" + _PAGE + r"(?=[\s.,;:)\]]|$)")
_NAME_PARA_PIN = re.compile(rf"\b({_NAME}),\s*" + _PARA)
# ND special short form (Redbook supplement): where "id." is unavailable but the
# full form appeared earlier in the same paragraph, the cite collapses to the
# first party's name plus the pinpoint. A PAGE pin takes "at" — "Falcon, at 836"
# (_NAME_AT_PIN, whose _PAGE requires digits and so never matches a ¶ pinpoint).
# A PARAGRAPH pin does not: "Kuntz, ¶ 11" (_NAME_PARA_PIN). _NAME_AT_PARA_PIN
# keeps reading the older "Kuntz, at ¶ 11" so drafts written before the
# supplement dropped the "at" still resolve.
_NAME_AT_PARA_PIN = re.compile(rf"\b({_NAME}),?\s+at\s+" + _PARA)

# Id. forms. The backreferenced (?P=mk) tolerates markdown italics (*Id.*)
# from pdf→markdown extraction; the lookbehind blocks word tails ("valid.",
# "said."). Bare Id. (no pin) additionally passes a sentence-context check.
_ID_PIN = re.compile(
    r"(?<![A-Za-z])(?P<mk>[*_]{0,2})(?P<word>[Ii]d\.)(?P=mk)"
    r"(?:\s+at\s+(?:¶¶?\s*(?P<para_at>\d+(?:\s*[-–]\s*\d+)?)"
    r"|(?P<page>\*\d+(?:\s*[-–]\s*\*?\d+)?|(?:\d{1,3}(?:,\d{3})+|\d+)(?:\s*[-–]\s*\d+(?:,\d{3})*)?)(?![\d,]\d))"
    r"|[,\s]+¶¶?\s*(?P<para>\d+(?:\s*[-–]\s*\d+)?))?"
)

# Bare "Rule N(x)" short forms — the rules analogue of the bare-name case
# pin. The full-cite matchers require a rule-set marker in the same cite;
# a later "Under Rule 60(b), relief requires ..." matches nothing there.
# These are CANDIDATES ONLY: scanner._resolve_pin_cites attributes each to
# a rule set via the marker ladder (trailing marker → nearest preceding
# marker → sole set among the document's full cites) and drops the
# unattributable ones. "Rules 12 and 56" (plural) deliberately does not
# match — conjunction handling is punted until a real document needs it.
# Subdivision components are 1-2 digits or 1-4 letters, so a year
# "(2007)" or a prose parenthetical never reads as a subdivision.
_RULE_PIN = re.compile(
    r"\b[Rr]ule\s+(\d{1,4}(?:\.\d{1,2}){0,2})"
    r"((?:\((?:\d{1,2}|[A-Za-z]{1,4})\))*)"
    r"(?!\d)(?!\.\d)(?![A-Za-z])"
)

# Sentence-context guard for a bare capitalized "Id.": the preceding
# non-space character must end a sentence or open a parenthetical.
_BARE_ID_PRECEDERS = ".;:!?]("

# A bare lowercase "id." must follow an opening paren or a citation signal.
_LOWER_ID_SIGNALS = ("(", "see", "see, e.g.,", "e.g.,", "cf.", "accord",
                     "citing", "quoting", "compare", "but see")


def _normalize_regional(reporter: str, series: str | None) -> str:
    """Match the full-cite reporter conventions: N.W.3d (no space), So. 3d."""
    reporter = re.sub(r"\.\s+", ".", reporter)   # "N. W." (West style) -> "N.W."
    if not series:
        return reporter
    if reporter == "So.":
        return f"So. {series}"
    return f"{reporter}{series}"


def _collapse(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _bare_id_allowed(text: str, start: int, word: str) -> bool:
    prefix = text[max(0, start - 24):start].rstrip(" \t\n*_\"'“”‘’")
    if word.startswith("I"):
        return not prefix or prefix[-1] in _BARE_ID_PRECEDERS
    lowered = prefix.lower()
    return any(lowered.endswith(sig) for sig in _LOWER_ID_SIGNALS)


def _name_ok(name: str) -> bool:
    lowered = name.lower().rstrip(".,")
    if lowered in _NOT_A_NAME or lowered in _SIGNALS:
        return False
    first = name.split()[0].lower().rstrip(".,")
    return first not in _NOT_A_NAME and first not in _SIGNALS and len(first) >= 3


def _pin(raw: str, position: int, *, jurisdiction: str = "", components: dict,
         pin_page: str | None = None, pin_paragraph: str | None = None,
         cite_type: CitationType = CitationType.CASE) -> Citation:
    if pin_paragraph:
        pinpoint = f"¶ {pin_paragraph}"
    elif pin_page:
        pinpoint = f"at {pin_page}"
    else:
        pinpoint = None
    return Citation(
        raw_text=raw,
        cite_type=cite_type,
        jurisdiction=jurisdiction,
        normalized=_collapse(raw),
        components=components,
        pinpoint=pinpoint,
        position=position,
        is_pin_cite=True,
        pin_page=pin_page,
        pin_paragraph=pin_paragraph,
    )


class PinCiteMatcher(BaseMatcher):
    def find_all(self, text: str) -> list[Citation]:
        results: list[Citation] = []

        # U.S. Reports / S. Ct.
        for pattern, reporter in ((_US_PIN, "U.S."), (_S_CT_PIN, "S. Ct.")):
            for m in pattern.finditer(text):
                results.append(_pin(
                    m.group(0), m.start(), jurisdiction="us",
                    components={"shape": "reporter_pin", "volume": m.group(1),
                                "reporter": reporter},
                    pin_page=m.group(2),
                ))

        # F.2d / F.3d / F.4th
        for m in _FED_PIN.finditer(text):
            results.append(_pin(
                m.group(0), m.start(), jurisdiction="us",
                components={"shape": "reporter_pin", "volume": m.group(1),
                            "reporter": f"F.{m.group(2)}"},
                pin_page=m.group(3),
            ))

        # F. Supp. / F. Supp. 2d / F. Supp. 3d
        for m in _F_SUPP_PIN.finditer(text):
            reporter = f"F. Supp. {m.group(2)}" if m.group(2) else "F. Supp."
            results.append(_pin(
                m.group(0), m.start(), jurisdiction="us",
                components={"shape": "reporter_pin", "volume": m.group(1),
                            "reporter": reporter},
                pin_page=m.group(3),
            ))

        # Statutes at Large / Federal Register short forms. "reporter" is the
        # series, the key scanner._resolve_pin_cites indexes them under.
        for pattern, series, ctype in (
                (_STAT_PIN, "Stat.", CitationType.SESSION_LAW),
                (_FR_PIN, "Fed. Reg.", CitationType.REGULATION)):
            for m in pattern.finditer(text):
                results.append(_pin(
                    m.group(0), m.start(), jurisdiction="us",
                    components={"shape": "reporter_pin", "volume": m.group(1),
                                "reporter": series, "series": series},
                    pin_page=m.group(2), cite_type=ctype,
                ))

        # Regional reporters (series optional — covers first series too)
        for m in _REGIONAL_PIN.finditer(text):
            results.append(_pin(
                m.group(0), m.start(),
                components={"shape": "reporter_pin", "volume": m.group(1),
                            "reporter": _normalize_regional(m.group(2), m.group(3))},
                pin_page=m.group(4),
            ))

        for m in _STATE_PIN.finditer(text):
            results.append(_pin(
                m.group(0), m.start(),
                components={"shape": "reporter_pin", "volume": m.group(1),
                            "reporter": normalize_state_reporter(m.group(2))},
                pin_page=m.group(3),
            ))

        # ND neutral "at ¶" short form (Supreme Court and Court of Appeals)
        for m in _ND_AT_PIN.finditer(text):
            results.append(_pin(
                m.group(0), m.start(), jurisdiction="nd",
                components={"shape": "reporter_pin", "year": m.group(1),
                            "court": "ND App" if m.group(2) else "ND",
                            "number": m.group(3)},
                pin_paragraph=m.group(4),
            ))

        # Id. forms
        for m in _ID_PIN.finditer(text):
            page = m.group("page")
            para = m.group("para_at") or m.group("para")
            if not page and not para and not _bare_id_allowed(text, m.start(), m.group("word")):
                continue
            results.append(_pin(
                m.group(0), m.start(),
                components={"shape": "id"},
                pin_page=page, pin_paragraph=para,
            ))

        # Bare "Rule N(x)" candidates. cite_type is COURT_RULE (unlike case
        # pins): a resolved rule pin refers to a rule, and consumers must
        # treat it as one. The scanner drops any candidate the
        # attribution ladder cannot assign to a rule set.
        for m in _RULE_PIN.finditer(text):
            subdivision = m.group(2) or None
            components = {"shape": "rule_pin", "rule": m.group(1)}
            if subdivision:
                components["subdivision"] = subdivision
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.COURT_RULE,
                jurisdiction="",
                normalized=_collapse(m.group(0)),
                components=components,
                pinpoint=subdivision,
                position=m.start(),
                is_pin_cite=True,
            ))

        # Shape 3 — bare-name candidates. Suppress any that overlap a
        # reporter/Id. candidate above (e.g. the "F.3d at 363" tail of a
        # shape-1 pin would otherwise also parse as a name candidate).
        taken = [(c.position, c.position + len(c.raw_text)) for c in results]

        def overlaps(start: int, end: int) -> bool:
            return any(s < end and start < e for s, e in taken)

        for pattern, group_kind in ((_NAME_AT_PIN, "page"),
                                    (_NAME_AT_PARA_PIN, "para"),
                                    (_NAME_PARA_PIN, "para")):
            for m in pattern.finditer(text):
                if overlaps(m.start(), m.end()):
                    continue
                name = m.group(1)
                words = name.split()
                if len(words) == 2 and words[0].lower().rstrip(".,") in _SIGNALS:
                    name = words[1]  # "See Harlow at 363" → "Harlow"
                if not _name_ok(name):
                    continue
                kwargs = {"pin_page": m.group(2)} if group_kind == "page" \
                    else {"pin_paragraph": m.group(2)}
                results.append(_pin(
                    m.group(0), m.start(),
                    components={"shape": "name_pin", "name": name},
                    **kwargs,
                ))

        results.sort(key=lambda c: c.position)
        return results


register(20, PinCiteMatcher())
