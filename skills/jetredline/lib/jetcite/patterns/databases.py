"""Unreported cases cited to a commercial database.

"2022 WL 9999999" and "2022 Tex. App. LEXIS 99999" are often the only citation
an unreported opinion has. Neither service has a public URL for a citation, so
the entry carries no source: a consumer learns that the authority exists and
that its text has to come from somewhere else, instead of never hearing of it.

Pinpoints are star pages: "2022 WL 9999999, at *6".
"""

import re

from jetcite.models import Citation, CitationType
from jetcite.patterns import register
from jetcite.patterns.base import BaseMatcher

DATABASE_REPORTER = re.compile(r"(?:^WL|LEXIS)$")

_WL = re.compile(r"\b((?:19|20)\d{2})\s+(WL)\s+(\d{3,9})\b")
# The court abbreviation is short words that begin with a capital: "U.S.
# Dist.", "Tex. App.", "N.D.". "App. Unpub." and the like fit the same shape.
_LEXIS = re.compile(
    r"\b((?:19|20)\d{2})\s+((?:[A-Z][\w.'’]{0,8}\s?){1,4}\s?LEXIS)\s+(\d{1,9})\b")


class DatabaseCitationMatcher(BaseMatcher):
    def find_all(self, text: str) -> list[Citation]:
        results = []
        for pattern in (_WL, _LEXIS):
            for m in pattern.finditer(text):
                year, database, number = m.groups()
                # One spelling for one database: "Minn.App. LEXIS" is
                # "Minn. App. LEXIS". Initials stay closed up ("U.S. Dist.").
                database = re.sub(r"\.(?=[A-Z][a-z]|LEXIS)", ". ", database)
                database = re.sub(r"\s+", " ", database)
                results.append(Citation(
                    raw_text=m.group(0),
                    cite_type=CitationType.CASE,
                    jurisdiction="us",
                    normalized=f"{year} {database} {number}",
                    components={"volume": year, "reporter": database, "page": number},
                    sources=[],
                    position=m.start(),
                ))
        return results


register(7, DatabaseCitationMatcher())
