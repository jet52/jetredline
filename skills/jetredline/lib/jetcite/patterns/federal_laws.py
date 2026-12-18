"""Federal session-law and register citations: Public and Private Laws,
the Statutes at Large, and the Federal Register.

    Pub. L. No. 111-148, § 1501        -> govinfo Public Law (104th Cong. on)
    124 Stat. 119, 242                 -> govinfo Statutes at Large PDF
    81 Fed. Reg. 31,376, 31,380        -> govinfo Federal Register PDF

Pub. L. and Stat. cites are session laws (``CitationType.SESSION_LAW``,
jurisdiction ``us``); a Fed. Reg. cite is a ``REGULATION``. A trailing page
pinpoint is kept as ``pinpoint = "at 242"``, the style the scanner uses for
case pins; the URL addresses the cited first page, the authority itself. The
govinfo link service resolves any page of a volume, so a pinpoint link is
``statute_url(volume, pin)`` / ``fr_url(volume, pin)``.
"""

import re

from jetcite.models import Citation, CitationType, Source
from jetcite.patterns import register
from jetcite.patterns.base import BaseMatcher
from jetcite.sources.govinfo import fr_url, plaw_url, statute_url

# A page number, with or without thousands commas ("31,376" or "31376").
_PAGE = r"(\d{1,3}(?:,\d{3})+|\d+)(?![\d])"

# An optional trailing pinpoint page (", 242" or ", 242-45"), refused when a
# word or section sign follows: in "124 Stat. 119, 42 U.S.C. § 18001" the
# "42" is the next citation's title, not a pin.
_PIN = (r"(?:,\s*" + _PAGE + r"(?:\s*[-–]\s*\d[\d,]*)?"
        r"(?!\s*[A-Za-z§¶]))?")

# Pub. L. No. 111-148 | Pub. L. 111-148 | Public Law 111-148 | P.L. 111-148 |
# Priv. L. No. 104-1 | Private Law 104-1, with an optional ", § 1501(b)".
_PLAW = re.compile(
    r"\b(?P<kind>Pub(?:lic)?\.?\s*L(?:aw)?\.?|P\.\s?L\.|Priv(?:ate)?\.?\s*L(?:aw)?\.?)"
    r"\s*(?:No\.?\s*)?(?P<congress>\d{1,3})\s*[-‑–—]\s*(?P<number>\d{1,4})(?![\d])"
    r"(?:,\s*§\s*(?P<section>\d+[A-Za-z]?(?:\([^)\s]+\))*))?",
    re.IGNORECASE,
)

# 124 Stat. 119 | 98 Stat.1976 (older opinions drop the space) | 68A Stat. 3
# (the Internal Revenue Code of 1954 volume, which govinfo's link service
# does not serve: recognized, no URL)
_STAT = re.compile(r"\b(?P<volume>\d{1,3}A?)\s+Stat(?:\.\s*|\s+)" + _PAGE + _PIN)

# 81 Fed. Reg. 31,376 | 81 FR 31376 (the Register's own style; case-sensitive)
# | 31 F.R. 7175 (older style). "F.R.D." is the Federal Rules Decisions
# reporter, never the Register.
_FR = re.compile(
    r"\b(?P<volume>\d{1,3})\s+(?:Fed\.\s?Reg\.|FR|F\.\s?R\.(?!\s?D\b))\s*" + _PAGE + _PIN)


def _int(page: str) -> int:
    return int(page.replace(",", ""))


def _bb(n: int) -> str:
    """A page number in Bluebook form (rule 6.2(a)): commas in numbers of
    five or more digits only, so "81 Fed. Reg. 31,376" but "1234"."""
    return f"{n:,}" if n >= 10000 else str(n)


class FederalLawMatcher(BaseMatcher):
    def find_all(self, text: str) -> list[Citation]:
        results = []

        for m in _PLAW.finditer(text):
            private = m.group("kind").lower().startswith("priv")
            congress, number = int(m.group("congress")), int(m.group("number"))
            if congress == 0 or number == 0:
                continue
            section = m.group("section")
            label = "Priv. L." if private else "Pub. L."
            urls = [plaw_url(congress, number, private, "html"),
                    plaw_url(congress, number, private, "pdf")]
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.SESSION_LAW,
                jurisdiction="us",
                normalized=f"{label} No. {congress}-{number}",
                components={"congress": str(congress), "number": str(number),
                            "private": private, "section": section},
                pinpoint=f"§ {section}" if section else None,
                sources=[Source("govinfo", u) for u in urls if u],
                position=m.start(),
            ))

        for m in _STAT.finditer(text):
            volume, page = m.group("volume"), _int(m.group(2))
            lettered = volume.endswith("A")
            if int(volume.rstrip("A")) == 0 or page == 0:
                continue
            pin = m.group(3)
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.SESSION_LAW,
                jurisdiction="us",
                normalized=f"{volume} Stat. {page}",
                components={"volume": str(volume), "page": str(page),
                            "series": "Stat."},
                pinpoint=f"at {_int(pin)}" if pin else None,
                sources=([] if lettered
                         else [Source("govinfo", statute_url(volume, page))]),
                position=m.start(),
            ))

        for m in _FR.finditer(text):
            volume, page = int(m.group("volume")), _int(m.group(2))
            if volume == 0 or page == 0:
                continue
            pin = m.group(3)
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.REGULATION,
                jurisdiction="us",
                normalized=f"{volume} Fed. Reg. {_bb(page)}",
                components={"volume": str(volume), "page": str(page),
                            "series": "Fed. Reg."},
                pinpoint=f"at {_bb(_int(pin))}" if pin else None,
                sources=[Source("govinfo", fr_url(volume, page))],
                position=m.start(),
            ))

        return results


register(2, FederalLawMatcher())
