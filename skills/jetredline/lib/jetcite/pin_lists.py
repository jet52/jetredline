"""Lists of pinpoints written once under one citation.

``Id. ¶¶ 7, 12`` and ``512 N.W.2d 470, 477, 480`` each cite two places. The
pattern modules match the first number (or range) and stop, and that stays so:
``raw_text``, ``pinpoint``, and every offset are what they were. This is a
post-match pass, like ``enumeration.py``, that reads the text after the first
pin and records every member in ``Citation.pins``.

A bare number after a comma is also what the next reporter volume, a year, or
ordinary prose looks like, so a member is accepted only when what follows it
fits a pinpoint:

* never when a capital letter or a section sign follows: ``, 999 N.W.2d 9175``
  is the parallel cite, ``, 2024 ND 156`` the next authority;
* always when punctuation, the end of the text, or another member follows;
* before running prose (``¶¶ 7 and 12 hold``) only to complete a ``¶¶`` that
  has named just one paragraph so far. ``¶ 7, 12 witnesses`` is not a list.

A range (``7-9``) is one member; its interior is not enumerated.
"""

from __future__ import annotations

import re

from jetcite.models import Citation, CitationType, Pin

__all__ = ["TRAILING_FULL_CITE_PIN", "TRAILING_PARA_PIN", "TRAILING_STAR_PIN",
           "attach_pin_lists", "pin_list_end"]

# The ¶ pin after a public-domain cite whose own pattern does not read one:
# "2021 IL App (1st) 999001, ¶ 6"; "2010 UT 999, ¶¶ 7, 12".
TRAILING_PARA_PIN = re.compile(
    r"^(?:\s*,\s*|\s+at\s+|\s+)(¶¶?)\s*(\d+(?:\s*[-–]\s*\d+)?)(?!\d)")
# The star page after a database cite: "2022 WL 9999999, at *6".
TRAILING_STAR_PIN = re.compile(r"^\s*,?\s*at\s+(\*\d+(?:\s*[-–]\s*\*?\d+)?)")

# A full cite's own trailing page pin: "259 N.W.2d 621, 627 (N.D. 1977)",
# with an optional footnote ("501 N.W.2d 739, 744 n.3" / "nn.3-4"). The
# letter lookahead refuses ", 627 N.W.2d" and ", 627 U.S." — a number
# followed by letters (or §) is the next citation's volume or a statute, not
# a pin; the footnote alternative is matched before that lookahead applies.
# The (?![0-9]) digit boundary keeps the engine from backtracking a blocked
# "627" down to "62" to dodge that lookahead.
TRAILING_FULL_CITE_PIN = re.compile(
    r"^\s*,\s*(\d+(?:\s*[-–]\s*\d+)?"
    r"(?:\s*nn?\.\s*\d+(?:\s*[-–]\s*\d+)?)?)(?![0-9])(?!\s*[A-Za-z§])")

_NUM = r"\d+(?:\s*[-–]\s*\d+)?"
_NOTE = r"(?:\s*nn?\.\s*\d+(?:\s*[-–]\s*\d+)?)?"

# The pin a match already ends with: "¶¶ 7", "¶ 12-15", "at 477".
_PARA_TAIL = re.compile(rf"(¶¶?)\s*({_NUM})$")
_PAGE_TAIL = re.compile(rf"\bat\s+({_NUM})$")

_SEP = r"(?:\s*,\s*(?:(?:and|&)\s+)?|\s+(?:and|&)\s+)"
_NEXT_PARA = re.compile(rf"{_SEP}(?:¶¶?\s*)?(\d{{1,3}}(?:\s*[-–]\s*\d{{1,3}})?)"
                        rf"(?!\d){_NOTE}")
_NEXT_PAGE = re.compile(rf"{_SEP}({_NUM})(?!\d){_NOTE}")

# What follows a member. A decimal ("12.5") or a thousands group ("31,380")
# means the digits read so far are not the whole number.
_PART_OF_NUMBER = re.compile(r"[.,]\d")
_NEXT_CITE = re.compile(r"\s*[A-Z§]")
_TERMINATOR = re.compile(r"\s*(?:$|[.,;:)\]('\"’”]|&|and\s+(?:¶|\d))")


def _start_of(c: Citation, text: str) -> int | None:
    """Where raw_text sits in text; position can be off by a few characters."""
    if text.startswith(c.raw_text, c.position):
        return c.position
    i = text.find(c.raw_text, max(0, c.position - 8), c.position + len(c.raw_text) + 8)
    return i if i >= 0 else None


def _is_neutral(c: Citation) -> bool:
    return "number" in c.components and "reporter" not in c.components


def _read_list(c: Citation, text: str) -> list[Pin]:
    start = _start_of(c, text)
    if start is None:
        return []
    end = start + len(c.raw_text)
    plural = False
    if m := _PARA_TAIL.search(c.raw_text):
        kind, plural = "paragraph", m.group(1) == "¶¶"
        first = Pin(m.group(2), kind, start + m.start(2), len(m.group(2)))
    elif m := _PAGE_TAIL.search(c.raw_text):
        kind = "page"
        first = Pin(m.group(1), kind, start + m.start(1), len(m.group(1)))
    elif not c.is_pin_cite and _is_neutral(c) and (
            m := TRAILING_PARA_PIN.match(text[end:end + 60])):
        kind, plural = "paragraph", m.group(1) == "¶¶"
        first = Pin(m.group(2), kind, end + m.start(2), len(m.group(2)))
        end += m.end()
    elif not c.is_pin_cite and (m := TRAILING_FULL_CITE_PIN.match(text[end:end + 60])):
        kind = "page"
        num = re.match(_NUM, m.group(1)).group(0)
        first = Pin(num, kind, end + m.start(1), len(num))
        end += m.end()
    else:
        return []

    # A footnote on the first pin ("¶¶ 7 n.2, 12") sits outside raw_text.
    end += re.match(_NOTE, text[end:end + 40]).end()

    pins = [first]
    # "¶¶" promises more than one paragraph; a range already keeps the promise.
    owed = plural and not re.search(r"[-–]", first.value)
    step = _NEXT_PARA if kind == "paragraph" else _NEXT_PAGE
    while m := step.match(text, end):
        after = text[m.end():m.end() + 12]
        if _PART_OF_NUMBER.match(after) or _NEXT_CITE.match(after):
            break
        if not _TERMINATOR.match(after) and not owed:
            break
        pins.append(Pin(m.group(1), kind, m.start(1), len(m.group(1))))
        owed = False
        end = m.end()
    return pins if len(pins) > 1 else []


def attach_pin_lists(citations: list[Citation], text: str) -> None:
    """Record every member of each case citation's pinpoint list.

    ``Citation.pins`` stays empty for a citation with one pinpoint or none:
    ``pinpoint`` already says it all there.
    """
    for c in citations:
        if c.cite_type == CitationType.CASE:
            c.pins = _read_list(c, text)


def pin_list_end(c: Citation) -> int:
    """Offset just past the citation, its whole pinpoint list included."""
    end = c.position + len(c.raw_text)
    if c.pins:
        end = max(end, c.pins[-1].position + c.pins[-1].length)
    return end
