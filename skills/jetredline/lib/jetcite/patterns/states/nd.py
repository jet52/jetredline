"""North Dakota-specific citation patterns: NDCC, NDAC, ND Constitution, ND Court Rules."""

import re

from jetcite.enumeration import EnumSpec, expand_enumerations
from jetcite.models import Citation, CitationType, Source
from jetcite.patterns import register
from jetcite.patterns.base import BaseMatcher
from jetcite.sources.ndconst import (
    OLD_SECTION_MAX,
    nd_constitution_old_url,
    nd_constitution_url,
)
from jetcite.sources.ndcourts import nd_court_rule_url, nd_local_rule_url
from jetcite.sources.ndlegis import ndac_url, ndcc_chapter_url, ndcc_section_url

# Inter-group separator inside an NDCC/NDAC section number: a single dash
# (ASCII hyphen-minus, the Unicode hyphen/dash family, or a minus sign) flanked
# by optional whitespace. Tolerating the whitespace lets a section number that
# the court's PDF wraps across a line — e.g. "28-32-\n46" or "28-32- 46" — still
# parse as one cite. Requiring an actual dash (not the old loose ``[^.\w]``) also
# drops a latent false positive where a comma between numbers was read as a
# separator. (Hardened 2026-06-20.)
_SEP = r'\s*[-‐‑‒–—―−]\s*'

# ---------------------------------------------------------------------------
# NDCC Section: N.D.C.C. § 12.1-32-01
# ---------------------------------------------------------------------------
# The marker accepts a PLURAL form ("§§", "Sections", "Secs.") as well as a
# singular one. Bluebook R3.3 requires the doubled symbol when more than one
# section is cited, so the plural is the ordinary spelling of a list — and
# "Sections 28-32-19 and 28-32-21, N.D.C.C." is the most common enumerated
# statute form in the ND corpus. Accepting only the singular dropped not just
# the tail members but the anchor with them.
#
# The trailing Century Code attribution is a LOOKAHEAD, not a consumed group.
# Consuming it swallowed the marker of a FOLLOWING citation: in
# "N.D.C.C. § 11-11-39, N.D.C.C. § 11-11-43" the first match ran through the
# second "N.D.C.C.", finditer resumed past it, and the second cite vanished
# outright. A lookahead validates the attribution without eating it. The
# boundary branch ("(?=\W)|$") is a lookahead for the same reason on a smaller
# scale: consuming the character left a sentence-final cite with the sentence's
# period in its raw_text ("N.D.C.C. § 14-09-06.2.").
_NDCC_SECTION = re.compile(
    r'(?:(?:N[\s.]*D[\s.]*C(?:ent)*[.\s]*C(?:ode)*[,.\s]{0,3}'
    r'(?:[^\s\d]{0,3}|[Ss]ections?|[Ss]ecs?)\s{0,4})'
    r'|(?:(?:[Ss]ections?|[Ss]ecs?\.?)\s+))'
    r'(\d{1,2})(?:\.(\d+))?'
    rf'{_SEP}(\d{{1,2}})(?:\.(\d+))?'
    rf'{_SEP}(\d{{1,2}})(?:\.(\d+))?'
    r'((?:\((?:\d{1,2}|[A-Za-z]{1,4})\))*)'  # subsection(s): "(1)(a)"
    r'(?:(?=[,\s]*(?:of\s+the\s+)?'
    r'(?:North\s+Dakota\s+Century\s+Code|N[\s.]*D[\s.]*C(?:ent)*[.\s]*C(?:ode)*))|(?=\W)|$)',
    re.IGNORECASE,
)

# NDCC Chapter: NDCC ch. 14-02
# Plural "chs." is accepted for the same reason as "§§" above: a chapter list
# ("N.D.C.C. chs. 57-39.2, 57-39.5, 57-39.6, and 57-40.2") is spelled with the
# plural, and rejecting it dropped the anchor as well as the tail.
_NDCC_CHAPTER = re.compile(
    r'(?:(?:N[\s.]*D[\s.]*C(?:ent)*[.\s]*C(?:ode)*[,.\s]{0,3}'
    r'(?:chs?\.|chs?|chapters?)\s+)'
    r'|(?:(?<!C\.\s)(?<!\w)(?:[Cc]hapters?|[Cc]hs?\.?)\s+))'
    r'(\d{1,2})(?:\.(\d+))?'
    rf'{_SEP}(\d{{1,2}})(?:\.(\d+))?',
    re.IGNORECASE,
)

# What follows an N.D.C.C. chapter match when the number goes on. Arity names
# the unit: an N.D.C.C. chapter has two groups and an N.D.A.C. chapter three,
# so "chapter 43-02-05" is the Administrative Code's chapter and reading its
# first two groups as "N.D.C.C. ch. 43-02" writes an authority that was never
# cited. That truncation produced a third of the chapter cross-references in
# the Administrative Code (651 of 1,975, 2026-11-30).
_CHAPTER_CONTINUES = re.compile(
    rf'(?P<sep>{_SEP})\d+(?:\.\d+)?(?P<fourth>{_SEP}\d)?')

# A Century Code label standing directly before a chapter marker ("North
# Dakota Century Code chapter 43-61-03"). A three-group number under that
# label is a section the drafter called a chapter, not an N.D.A.C. chapter.
_CENTURY_CODE_BEFORE = re.compile(
    r'(?:Century\s+Code|N[\s.]*D[\s.]*C(?:ent)*[.\s]*C(?:ode)*)[,.\s]{0,3}$',
    re.IGNORECASE,
)

# The same label standing after the number, past the rest of a range:
# "chapter 15-47-27 of the North Dakota Century Code", "Chapter 10-04-17,
# N.D.C.C.", "Chapter 58-03-11 to 58-03-15 of the North Dakota Century Code".
_CENTURY_CODE_AFTER = re.compile(
    rf'(?:\s*(?:to|through|and|[-–—,])\s*\d[\d.]*(?:{_SEP}\d[\d.]*)*)*'
    r'[,\s]*(?:of\s+(?:the\s+)?)?'
    r'(?:North\s+Dakota\s+Century\s+Code|N[\s.]*D[\s.]*C(?:ent)*[.\s]*C(?:ode)*)',
    re.IGNORECASE,
)

# An Administrative Code label after the number settles it the other way,
# whatever stands before: "N.D.C.C. Chapter 75-01-01, N.D.A.C., describes"
# is two sentences, and the first one's label is not this chapter's.
_ADMIN_CODE_AFTER = re.compile(
    r'[,\s]*(?:of\s+(?:the\s+)?)?'
    r'(?:(?:North\s+Dakota\s+|state\'s\s+)?Admin(?:istrative)?\.?\s+Code'
    r'|N[\s.]*D[\s.]*A(?:dm(?:in)?)?[.\s]*(?:Code|C))',
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# NDAC: N.D.A.C. § 43-02-05-01
# The title group runs to three digits: titles 108 and 112 exist.
# ---------------------------------------------------------------------------
_NDAC_SECTION = re.compile(
    r'N[\s.]*D[\s.]*A(?:dmin)*[.\s]*(?:Code|C|Rules|R)*[,.\s]*[^\s\d]{0,3}\s*'
    rf'(\d{{1,3}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?){_SEP}'
    rf'(\d{{2}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?)',
    re.IGNORECASE,
)

_NDAC_CHAPTER = re.compile(
    r'N[\s.]*D[\s.]*A(?:dmin)*[.\s]*(?:Code|C|Rules|R)*[,.\s]{0,2}'
    r'(?:chs?\.|chs?|chapters?)\s*'
    rf'(\d{{1,3}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?)'
    rf'(?!\d)(?!\.\d)(?!{_SEP}\d)',
    re.IGNORECASE,
)

# N.D.A.C. chapter with no code named: "chapter 43-02-05". Three groups are
# enough, as four are for a section (_NDAC_SECTION_FWD): the Century Code has
# no three-group chapter. The lookaheads keep it off the head of a four-group
# section number.
_NDAC_CHAPTER_BARE = re.compile(
    r'(?<!\w)(?:chapters?|chs?\.?)\s+'
    rf'(\d{{1,3}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?)'
    rf'(?!\d)(?!\.\d)(?!{_SEP}\d)',
    re.IGNORECASE,
)

_NDAC_REVERSE = re.compile(
    rf'(?<!\d)(\d{{1,3}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?){_SEP}'
    rf'(\d{{2}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?)'
    r'(?:(?:\([a-z\d]*\))*|[^\d;\]])(?:,\s{0,3})'
    r'N[\s.]*D[\s.]*A(?:dmin)*[.\s]*(?:Code|C|Rules|R)*',
    re.IGNORECASE,
)

# NDAC section written in prose with a forward "Section"/"Sec." cue:
#   "Section 75-02-04.1-07(7) of the North Dakota Administrative Code"
#   "Section 75-02-04.1-07"  (bare four-group number)
# A fourth number group distinguishes NDAC (title-article-chapter-section)
# from NDCC (title-chapter-section), so a four-group "Section" cite is NDAC.
# The trailing "Administrative Code" cue is optional; the fourth group alone
# is sufficient. The optional "(n)" is captured as a subsection pinpoint.
_NDAC_SECTION_FWD = re.compile(
    r'(?:[Ss]ections?|[Ss]ecs?\.?)\s+'
    rf'(\d{{1,3}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?){_SEP}'
    rf'(\d{{2}}(?:\.\d+)?){_SEP}(\d{{2}}(?:\.\d+)?)'
    r'(?:\(([^)]+)\))?'
    r'(?:[,\s]*(?:of\s+the\s+)?'
    r'(?:North\s+Dakota\s+Admin(?:istrative)?\s+Code'
    r'|N[\s.]*D[\s.]*A(?:dmin)*[.\s]*(?:Code|C))|\W|$)',
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# ND Constitution: N.D. Const. art. I, § 20
# `D(?:ak(?:ota)?)?` also accepts archaic `N. Dak.` / `N.Dak.`
# ---------------------------------------------------------------------------
_ND_CONST_SHORT = re.compile(
    r'N(?:orth)?[\s.]*D(?:ak(?:ota)?)?[\s.]*Const(?:itution)?[.\s]*'
    # Plural "§§" / "Sections" accepted: "N.D. Const. art. VI, §§ 2 and 6" is
    # the most common enumerated citation in the ND corpus, and a singular-only
    # marker rejected the anchor along with the list.
    r'(?:art\.|[Aa]rticle)\s*([IVX]+)[,\s]*(?:§§?|[Ss]ec(?:tion)?s?\.?)\s*(\d+)',
    re.IGNORECASE,
)

_ND_CONST_LONG = re.compile(
    r'(?:Article|Art\.?)\s+\[?([IVX]+)\]?[,\s]+(?:section|sec\.?)\s+(\d+)'
    r'(?:(?:\([a-z\d]*\))*|\D)\s+of\s+the\s+'
    r'N(?:orth)?\s*D(?:ak(?:ota)?)?\s*Const(?:itution)?',
    re.IGNORECASE,
)

# Pre-1981 (1889 numbering) ND Constitution: sections were numbered
# continuously 1-217 with no article, so old cites are section-only —
# "section 121 of the Constitution," "Section 121, N.D. Const.,"
# "N.D. Const. § 121." Normalized to "N.D. Const. § NNN" (the
# const_crosswalk old_cite format).

# One leading section number plus an optional enumeration tail
# ("185 and 186", "179, 180, and 181"); each number becomes its own cite.
# Old numbering is integer-only (1-217): a DECIMAL continuation means the
# number belongs to something else ("N.D. Const., Section 16.1-11-08,
# N.D.C.C." is a statute cite in a string cite, not old § 16), as does a
# statute-shaped dash chain ("Sec. 11-1002, NDRC 1943" = dash + 4 digits;
# "Section 54-03-01" = dash-separated chain). A section RANGE is kept —
# "Secs. 130, 166–173" cites old § 166 (range tails stay unparsed).
_NOT_STATUTE_NUM = r'(?!\.\d)(?![-–—]\d{4})(?![-–—]\d{1,3}[.\-–—]\d)'
_OLD_SECTION_LIST = (
    rf'(\d{{1,3}})(?!\d){_NOT_STATUTE_NUM}'
    rf'((?:\s*,\s*(?:and\s+)?\d{{1,3}}|\s+and\s+\d{{1,3}})*)(?!\d){_NOT_STATUTE_NUM}'
)

# Optional spelled-out attribution after "Constitution": "of North Dakota",
# "of the State of North Dakota", "of the state", "of 1889".
_OLD_CONST_OF_ND = (
    r'(?:\s+of\s+(?:the\s+)?(?:(?:State\s+of\s+)?North\s+Dakota|state\b|1889))?'
)

# Trailing form: "section(s) N [...] of the [state|North Dakota|1889]
# Constitution [of North Dakota]" / "Section N, N.D. Const." The attribution
# vocabulary is closed (state, our, N.D., 1889, original...), so
# "section 2 of the United States Constitution" cannot match; the lookahead
# additionally rejects "of the Constitution of the United States".
_ND_CONST_OLD_TRAIL = re.compile(
    r'(?:§§?|(?<![A-Za-z])[Ss]ec(?:tion)?s?\.?)\s*'
    rf'{_OLD_SECTION_LIST}'
    r'[,\s]*(?:of\s+)?(?:the\s+|our\s+)?'
    r'(?:(?:1889|original|old|former)\s+)?'
    r'(?:(?:North\s+Dakota|N[.\s]*D(?:ak)?[.\s]*|state)\s+)?'
    r'Const(?:itution\b|\.)'
    rf'{_OLD_CONST_OF_ND}'
    r'(?!\s+of\b)'
    # A ROMAN-numbered article right after "Const." means the section numbers
    # belong to a MODERN article-scoped cite read tail-first ("Sections 1
    # and 10, N.D. Const. art. III"); ", Article I" likewise. Arabic-numbered
    # ("Constitution, article 28 of Amendments thereto") is a pre-1981
    # amendment article — a real old-numbering context, kept. A new sentence
    # ("... Constitution. Article VI provides") is not rejected: the no-comma
    # branch requires the abbreviated "Art." form.
    r'(?!\s*,\s*[Aa]rt(?:icle)?\b\.?\s*\[?[IVXLC])(?!\s+[Aa]rt\b\.\s*\[?[IVXLC])',
    re.IGNORECASE,
)

# Leading form: "N.D. Const. § 121", "Constitution, § 121". A bare "Const."
# (no ND marker, not spelled out) is NOT accepted — that shape belongs to
# other jurisdictions' cites ("Iowa Const. ...").
_ND_CONST_OLD_LEAD = re.compile(
    r'(?:N(?:orth)?[\s.]*D(?:ak(?:ota)?)?[\s.]*Const(?:itution\b|\.)|Constitution\b)'
    rf'{_OLD_CONST_OF_ND}'
    r'[,\s]*(?:§§?|(?<![A-Za-z])[Ss]ec(?:tion)?s?\.?)\s*'
    rf'{_OLD_SECTION_LIST}'
    # "N.D.Const., section 6, of that same Article" — the section number is
    # scoped to an article named earlier in the sentence, not old numbering.
    r'(?!,?\s*of\s+th(?:at|e)\s+same\s+[Aa]rt)',
    re.IGNORECASE,
)

# Reject an old-form match when the immediately preceding text shows it is
# really an article-scoped cite ("Article II, section 1 of the Constitution",
# including a bracket-altered quotation "article [I], section 1 ...")
# or a federal one ("United States Constitution, § 2"). The article branch
# tolerates an intervening enumeration chain ("Article I, § 3 and § 4 of
# the ..." — the § 4 match is the tail of the SAME article-scoped cite) and
# an intervening star-page marker ("Article VI, [*348] Section 3 of the ...").
_OLD_CONST_BAD_PREFIX = re.compile(
    r'\b(?:[Aa]rt(?:icle)?\.?\s*\[?[IVXLCivxlc\d]+\]?\s*[,.]?'
    # comma/and only — a SEMICOLON ends a string cite, so "U.S. Const.
    # art. 1, § 10; N.D. Const. § 16" must not chain into the ND cite
    r'(?:\s*(?:§§?|[Ss]ec(?:tions?)?\.?)\s*\d+(?:\.\d+)?,?\s*(?:and\s+)?)*'
    r'(?:\s*\[\*\d+\])?'
    r'|U\.?\s*S\.?|United\s+States|[Ff]ed(?:eral)?\.?)\s*$'
)

# A bare-"Constitution" lead match ("Constitution, § 2") preceded by a
# capitalized word is another jurisdiction's constitution ("Montana
# Constitution, § 2, art. 8") — the closed attribution vocabulary can't see
# words the pattern never consumes. Allowlist the capitalized words that
# legitimately precede an ND "Constitution, § N" in running text. A lowercase
# "new"/"proposed"/"revised" marks a REPLACEMENT document ("The new
# constitution § 5" = the post-1981 text, cited article-form elsewhere), not
# the 1889 numbering.
_BARE_CONST_OK_PREFIX = frozenset({"The", "State", "Our", "Said"})
_BARE_CONST_BAD_LOWER = frozenset({"new", "proposed", "revised"})
_CAP_WORD_BEFORE = re.compile(r'([A-Z][a-zA-Z]+)\s+$')
_WORD_BEFORE = re.compile(r'([A-Za-z]+)\s+$')

# ---------------------------------------------------------------------------
# ND Court Rules
# ---------------------------------------------------------------------------

# N.D.R.Ct. 3-part: Rule 8.3.1
# The trailing-form gap between the rule number and the set marker excludes
# ";" throughout: a semicolon is a string-cite boundary, so "2024 ND 4;
# N.D.R.Civ.P. 60(b)" must not read the neutral cite's "4" as a rule number.
# "]" is excluded for the same reason: it closes a paragraph marker, so
# "[¶12] N.D.R.Civ.P. 55(a)(3)" must not read the marker's "12" as one
# either. That form opens paragraphs throughout ND opinions and the
# markdown extracted from them, and where the trailing and leading rule
# numbers have the same arity (N.D.R.Ev., N.D. Sup. Ct. Admin. R.) the
# phantom match overlaps and *replaces* the real cite rather than merely
# adding to it.
#
# Every trailing form also carries "(?<![\d.])" before its rule number, so a
# lower-arity pattern cannot match the tail of a higher-arity number: without
# it "Rule 8.3.1, N.D.R.Ct." yielded both 8.3.1 and a spurious 3.1, and
# "Rule 8.3, N.D. Sup. Ct. Admin. R." both 8.3 and a spurious 3. Neither is
# caught by the two dedup passes in find_all — the tail starts at a later
# position and normalizes differently, so it is neither a same-position
# collision nor an equal-normalized overlap. The leading forms need no such
# guard: there the short match starts at the shared rule-set marker, so the
# same-position pass already keeps the longer one. A rule number never begins
# immediately after a digit or a period, which is what makes the lookbehind
# safe on the patterns that have no shorter sibling today.
_NDRCT_3 = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d{1,2})\.(\d{1,2})\.(\d{1,2})'
    r'(?:(?:\([a-z\d]*\))*|[^\d;\]])[,\s]*N[\s.]*D[\s.]*R[\s.]*Ct[\s.]*'
    r'|N[\s.]*D[\s.]*R[\s.]*Ct[.\s]*(?:Rules?\s+)?(\d{1,2})\.(\d{1,2})\.(\d{1,2}))',
    re.IGNORECASE,
)

# N.D.R.Ct. 2-part: Rule 11.10
_NDRCT_2 = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d{1,2})\.(\d{1,2})'
    r'(?:(?:\([a-z\d]*\))*|[^.\d;\]])[,\s]*N[\s.]*D[\s.]*R[\s.]*Ct[\s.]*'
    r'|N[\s.]*D[\s.]*R[\s.]*Ct[.\s]*(?:Rules?\s+)?(\d{1,2})\.(\d{1,2}))',
    re.IGNORECASE,
)

# N.D. Sup. Ct. Admin. R. 2-part
_ADMIN_2 = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d{1,2})\.(\d{1,2})'
    r'(?:(?:\([a-z\d]*\))*|[^.\d;\]])[,\s]*'
    r'N[\s.]*D[\s.]*Sup[\s.]*Ct[\s.]*Admin[\s.]*R[\s.]*'
    r'|N[\s.]*D[\s.]*Sup[\s.]*Ct[\s.]*Admin[\s.]*R[.\s]*(?:Rules?\s+)?(\d{1,2})\.(\d{1,2}))',
    re.IGNORECASE,
)

# N.D. Sup. Ct. Admin. R. 1-part
_ADMIN_1 = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d{1,2})'
    r'(?:(?:\([a-z\d]*\))*|[^.\d;\]])[,\s]*'
    r'N[\s.]*D[\s.]*Sup[\s.]*Ct[\s.]*Admin[\s.]*R[\s.]*'
    r'|N[\s.]*D[\s.]*Sup[\s.]*Ct[\s.]*Admin[\s.]*R[.\s]*(?:Rules?\s+)?(\d{1,2})(?![.\d]))',
    re.IGNORECASE,
)

# N.D.R.Ev. (3-4 digit rule numbers)
_NDREV = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d{3,4})'
    r'(?:(?:\([a-z\d]*\))*|[^\d;\]])[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Ev(?:id|idence)?[\s.]*'
    r'|N[\s.]*D[\s.]*R[\s.]*Ev(?:id|idence)?[.\s]*(?:Rules?\s+)?(\d{3,4}))',
    re.IGNORECASE,
)

# Procedural rules: N.D.R.Civ.P., N.D.R.Crim.P., N.D.R.App.P., N.D.R.Juv.P.
_PROC_RULES = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d{1,2}(?:\.\d{1,2})?)'
    r'(?:(?:\([a-z\d]*\))*|[^.\d;\]])[,\s]*'
    r'(?:North\s+Dakota\s+Rules?\s+of\s+(Civil|Criminal|Appellate|Juvenile)\s+Procedure'
    r'|N[\s.]*D[\s.]*R[\s.]*(Civ|Crim|App|Juv)(?:il|inal|ellate|enile)?[\s.]*'
    r'P(?:rocedure)?[\s.]*))',
    re.IGNORECASE,
)

# Also match "N.D.R.Civ.P. Rule 12" (rule set first)
_PROC_RULES_PREFIX = re.compile(
    r'N[\s.]*D[\s.]*R[\s.]*(Civ|Crim|App|Juv)(?:il|inal|ellate|enile)?[\s.]*'
    r'P(?:rocedure)?[.\s]*(?:Rules?\s+)?(\d{1,2}(?:\.\d{1,2})?)',
    re.IGNORECASE,
)

# N.D.R. Prof. Conduct
_PROF_CONDUCT = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d)\.(\d+)'
    r'(?:(?:\([a-z\d]*\))*|[^\d;\]])[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Prof(?:essional)?[\s.]*Conduct[\s.]*'
    r'|N[\s.]*D[\s.]*R[\s.]*Prof(?:essional)?[\s.]*Conduct[.\s]*(?:Rules?\s+)?(\d)\.(\d+))',
    re.IGNORECASE,
)

# N.D.R. Lawyer Discipl.
_LAWYER_DISCIPL = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d)\.(\d+)'
    r'(?:(?:\([a-z\d]*\))*|[^\d;\]])[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Lawyer[\s.]*Discipl(?:ine)?[\s.]*'
    r'|N[\s.]*D[\s.]*R[\s.]*Lawyer[\s.]*Discipl(?:ine)?[.\s]*(?:Rules?\s+)?(\d)\.(\d+))',
    re.IGNORECASE,
)

# N.D. Code Jud. Conduct (Canon:Rule format)
_JUD_CONDUCT_CANON = re.compile(
    r'Canon\s+(\d)\s*:\s*Rule\s+(\d)\.(\d+)'
    r'(?:(?:\([a-z\d]*\))*|[^\d;\]])[,\s]*'
    r'N[\s.]*D[\s.]*Code[\s.]*Jud(?:icial)?[\s.]*Conduct',
    re.IGNORECASE,
)

# N.D. Code Jud. Conduct (Rule X.Y format)
_JUD_CONDUCT_RULE = re.compile(
    r'N[\s.]*D[\s.]*Code[\s.]*Jud(?:icial)?[\s.]*Conduct[.\s]*'
    r'(?:Rules?\s+)?(\d)\.(\d+)',
    re.IGNORECASE,
)

# N.D.R. Juv. P. decimal
_JUV_DECIMAL = re.compile(
    r'(?:(?:Rules?\s+)?(?<![\d.])(\d{1,2})\.(\d{1,2})'
    r'(?:(?:\([a-z\d]*\))*|[^\d;\]])[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Juv(?:enile)?[\s.]*P(?:rocedure)?[\s.]*'
    r'|N[\s.]*D[\s.]*R[\s.]*Juv(?:enile)?[\s.]*P(?:rocedure)?[.\s]*(?:Rules?\s+)?(\d{1,2})\.(\d{1,2}))',
    re.IGNORECASE,
)

# N.D.R. Continuing Legal Ed.
_CLE = re.compile(
    r'(?:N[\s.]*D[\s.]*R[\s.]*Continuing[\s.]*Legal[\s.]*Ed[.\s]*(?:Rules?\s+)?(\d+)'
    r'|(?:Rules?\s+)?(\d+)[,\s]*N[\s.]*D[\s.]*R[\s.]*Continuing[\s.]*Legal[\s.]*Ed)',
    re.IGNORECASE,
)

# N.D. Admission to Practice R. decimal
_ADMISSION_DEC = re.compile(
    r'(?:N[\s.]*D[\s.]*Admission[\s.]*to[\s.]*Practice[\s.]*R[.\s]*(?:Rules?\s+)?(\d+)\.(\d+)'
    r'|(?:Rules?\s+)?(\d+)\.(\d+)[,\s]*N[\s.]*D[\s.]*Admission[\s.]*to[\s.]*Practice[\s.]*R)',
    re.IGNORECASE,
)

# N.D. Admission to Practice R. simple
_ADMISSION = re.compile(
    r'(?:N[\s.]*D[\s.]*Admission[\s.]*to[\s.]*Practice[\s.]*R[.\s]*(?:Rules?\s+)?(\d+)(?![.\d])'
    r'|(?:Rules?\s+)?(\d+)(?![.\d])[,\s]*N[\s.]*D[\s.]*Admission[\s.]*to[\s.]*Practice[\s.]*R)',
    re.IGNORECASE,
)

# N.D. Stds. Imposing Lawyer Sanctions
_SANCTIONS = re.compile(
    r'(?:N[\s.]*D[\s.]*Stds?[\s.]*Imposing[\s.]*Lawyer[\s.]*Sanctions[.\s]*(\d+)'
    r'|(\d+)[,\s]*N[\s.]*D[\s.]*Stds?[\s.]*Imposing[\s.]*Lawyer[\s.]*Sanctions)',
    re.IGNORECASE,
)

# Local Rules
_LOCAL = re.compile(r'Local[\s.]*Rule[\s.]*(\d{1,4}(?:-\d+)?)', re.IGNORECASE)

# (first, last) group of each rule pattern's trailing-form number, for _rule_matches
_TRAILING_GROUPS = {
    _NDRCT_3: (1, 3), _NDRCT_2: (1, 2), _ADMIN_2: (1, 2), _ADMIN_1: (1, 1), _NDREV: (1, 1),
    _PROC_RULES: (1, 1), _PROF_CONDUCT: (1, 2), _LAWYER_DISCIPL: (1, 2), _JUV_DECIMAL: (1, 2),
    _CLE: (2, 2), _ADMISSION_DEC: (3, 4), _ADMISSION: (2, 2), _SANCTIONS: (2, 2),
}

# N.D. Sup. Ct. Admin. Order — the Supreme Court's administrative orders
# (Order 25 suspended jury trials during COVID-19), a set distinct from
# N.D. Sup. Ct. Admin. R.
#
# Discrimination matters here: "Administrative Order" alone is ordinary prose
# for an AGENCY order in ND opinions ("the State Engineer's Administrative
# Order 10-1", a highway-commissioner licence revocation). Two cues make a
# reference unambiguous, and nothing else is extracted:
#   1. the set is named        — "N.D. Sup. Ct. Admin. Order 25"
#   2. the court owns it       — "this Court's Administrative Order 25",
#                                "Administrative Order No. 1 of this Court"
# A hyphen-suffixed number ("10-1", "2-1979") is an agency docket form and is
# excluded outright. Corpus-verified 2026-07-31: these cues cover every
# genuine reference; bare "Administrative Order 25" repeats inside an opinion
# that already gave a full cite are deliberately left to the full cite rather
# than guessed at.
_ADMIN_ORDER = re.compile(
    r'(?:N[\s.]*D[\s.]*)?Sup(?:reme)?[\s.]*Ct?(?:ourt)?[\s.]*'
    r'Admin(?:istrative)?[\s.]*Order[\s.]*(?:No[\s.]*)?(\d{1,3})(?!\s*-\s*\d)',
    re.IGNORECASE,
)

_ADMIN_ORDER_POSSESSIVE = re.compile(
    r'(?:this\s+Court\'?s?\s+Administrative[\s.]*Order[\s.]*(?:No[\s.]*)?'
    r'(\d{1,3})(?!\s*-\s*\d)'
    r'|Administrative[\s.]*Order[\s.]*(?:No[\s.]*)?(\d{1,3})(?!\s*-\s*\d)'
    r'\s+of\s+this\s+Court)',
    re.IGNORECASE,
)

# N.D.R. Proc. R. — the court writes "N.D.R.Proc.R. § 3.1", so the section
# sign is optional and the number may carry a decimal part.
_PROC_R = re.compile(
    r'(?:N[\s.]*D[\s.]*R[\s.]*Proc[\s.]*R[.\s]*(?:§\s*)?(?:Rules?\s+)?'
    r'(\d+(?:\.\d+)?)'
    r'|(?:§\s*)?(?:Rules?\s+)?(\d+(?:\.\d+)?)[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Proc[\s.]*R)',
    re.IGNORECASE,
)

# N.D.R. Local Ct. Pr.
_LOCAL_CT = re.compile(
    r'(?:N[\s.]*D[\s.]*R[\s.]*Local[\s.]*Ct[\s.]*P[\s.]*R?[.\s]*(?:§\s*)?'
    r'(?:Rules?\s+)?(\d+(?:\.\d+)?)'
    r'|(?:§\s*)?(?:Rules?\s+)?(\d+(?:\.\d+)?)[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Local[\s.]*Ct[\s.]*P[\s.]*R?)',
    re.IGNORECASE,
)

# N.D.R. Jud. Conduct Commission decimal
_JUD_COMM_DEC = re.compile(
    r'(?:N[\s.]*D[\s.]*R[\s.]*Jud(?:icial)?[\s.]*Conduct[\s.]*Comm(?:ission)?[.\s]*'
    r'(?:Rules?\s+)?(\d+)\.(\d+)'
    r'|(?:Rules?\s+)?(\d+)\.(\d+)[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Jud(?:icial)?[\s.]*Conduct[\s.]*Comm(?:ission)?)',
    re.IGNORECASE,
)

# N.D.R. Jud. Conduct Commission simple
_JUD_COMM = re.compile(
    r'(?:N[\s.]*D[\s.]*R[\s.]*Jud(?:icial)?[\s.]*Conduct[\s.]*Comm(?:ission)?[.\s]*'
    r'(?:Rules?\s+)?(\d+)(?![.\d])'
    r'|(?:Rules?\s+)?(\d+)(?![.\d])[,\s]*'
    r'N[\s.]*D[\s.]*R[\s.]*Jud(?:icial)?[\s.]*Conduct[\s.]*Comm(?:ission)?)',
    re.IGNORECASE,
)

# Ltd. Practice of Law by Law Students R. — the rules print their numbers as
# roman numerals in the headings but the corpus cites them in arabic
# ("Ltd. Practice of Law by Law Students R. 3"), so a roman capture is
# converted. Corpus-verified 2026-07-31: all 118 mentions of this set in ND
# opinions are counsel-appearance lines ("appearing under the Rule on the
# Limited Practice of Law by Law Students"), never a numbered citation — the
# pattern exists so a future numbered cite normalizes correctly, and the
# unnumbered appearance lines correctly yield nothing.
_STUDENT = re.compile(
    r'(?:Limited\s+Practice\s+of\s+Law\s+by\s+Law\s+Students|'
    r'N[\s.]*D[\s.]*Student[\s.]*Practice[\s.]*R(?:ule)?)'
    r'[.\s]*R?[.\s]*(?:§\s*)?([IVX]+|\d{1,2})(?![\d\w])',
    re.IGNORECASE,
)

_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10}


def _roman_to_arabic(s: str) -> str:
    """'VII' -> '7'. Returns the input unchanged if it is already arabic."""
    if s.isdigit():
        return s
    total = prev = 0
    for ch in reversed(s.upper()):
        v = _ROMAN_VALUES.get(ch)
        if v is None:
            return s
        total = total - v if v < prev else total + v
        prev = max(prev, v)
    return str(total)

_PROC_MAP = {
    "civil": "ndrcivp", "civ": "ndrcivp",
    "criminal": "ndrcrimp", "crim": "ndrcrimp",
    "appellate": "ndrappp", "app": "ndrappp",
    "juvenile": "ndrjuvp", "juv": "ndrjuvp",
}


# A trailing-form rule cite ("Rule 56, N.D.R.Civ.P.") reads the number BEFORE the rule set.
# Three things that sit in that place are not rule numbers:
#   * the last component of a Century Code section or chapter: "N.D.C.C. § 28-26-06(5),
#     N.D.R.Civ.P." is not Rule 6, and "ch. 27-20.3. N.D.R.Juv.P." is not Rule 3. A range of
#     rules ("Rules 26-37, N.D.R.Civ.P.") has one hyphen and is kept;
#   * a number across a paragraph break: "...32.2-02\n\nNDRCivP 49(a)" is not Rule 2;
#   * a section of the Revised Code of 1943: "Section 32-1503, N.D.Rev.Code of 1943" (and
#     "ND Revised Code") is not N.D.R.Ev. 1503 -- "Rev" followed by "Code"/"ised".
# Measured over the ND opinions 2026-11-24: 8, 1 and 13 sites, every one a phantom.
_SECTION_TAIL = re.compile(r'(?:\d[\d.]*[-\u2013]\d+[\d.]*|\bch(?:apter|s?\.)\s*\d[\d.]*)[-\u2013]$',
                           re.IGNORECASE)
_RULE_SET_START = re.compile(r'N[\s.]*D|North', re.IGNORECASE)
_REV_CODE = re.compile(r'N[\s.]*D[\s.]*Rev(?:ised|[\s.]*Codes?\b|[\s.]*C\.)')


def _rule_matches(pattern, text):
    """``pattern.finditer(text)`` without the trailing-form phantoms described above.
    ``_TRAILING_GROUPS`` names the first and last group of each pattern's trailing-form
    number; a pattern not listed there (a leading-only form) is passed through."""
    groups = _TRAILING_GROUPS.get(pattern)
    if not groups:
        yield from pattern.finditer(text)
        return
    pos = 0
    while True:
        m = pattern.search(text, pos)
        if m is None:
            return
        if m.start(groups[0]) >= 0:
            a, b = m.start(groups[0]), m.end(groups[1])
            mk = _RULE_SET_START.search(text, b, m.end())
            if (_SECTION_TAIL.search(text[max(0, a - 30):a])
                    or (mk and re.search(r'\n\s*\n', text[b:mk.start()]))
                    or (mk and _REV_CODE.match(text, mk.start()))):
                # resume AT the rule set: the phantom swallowed it, and a leading-form cite
                # may start there ("§ 472.\n\nN.D.R.Evid. 503")
                pos = mk.start() if mk else m.end()
                continue
        yield m
        pos = m.end() if m.end() > m.start() else m.end() + 1


def _first_groups(m, *pairs):
    """From alternating regex groups, return the first non-None pair."""
    for pair in pairs:
        values = [m.group(i) for i in pair]
        if values[0] is not None:
            return values
    return [None] * len(pairs[0])


class NDMatcher(BaseMatcher):
    def find_all(self, text: str) -> list[Citation]:
        results = []
        self._match_ndcc(text, results)
        self._match_ndac(text, results)
        self._match_nd_const(text, results)
        self._match_nd_rules(text, results)
        # Deduplicate in two passes. First, when two matches start at the same
        # position, keep the one with the longer raw_text (more specific match) —
        # this drops, e.g., a truncated NDCC match in favor of the fuller NDAC one.
        by_pos: dict[int, Citation] = {}
        for cite in results:
            if cite.position not in by_pos or len(cite.raw_text) > len(by_pos[cite.position].raw_text):
                by_pos[cite.position] = cite
        # Second, collapse overlapping matches that normalize to the SAME citation
        # (one textual cite parsed two ways, e.g. a forward "Section X" match and a
        # reverse "X, N.D.A.C." match), keeping the longer raw_text. Distinct cites
        # have different normalized forms, and separate occurrences of one cite sit
        # at non-overlapping positions, so both are preserved.
        ordered = sorted(by_pos.values(), key=lambda c: (c.position, -len(c.raw_text)))
        kept: list[Citation] = []
        for cite in ordered:
            start, end = cite.position, cite.position + len(cite.raw_text)
            if any(
                k.normalized == cite.normalized
                and start < k.position + len(k.raw_text)
                and k.position < end
                for k in kept
            ):
                continue
            kept.append(cite)

        # Recover the tail members of enumerated lists ("N.D.C.C. §§ 11-11-39,
        # 11-11-43, and 28-34-01"). Runs on the deduplicated anchors so a cite
        # parsed two ways expands once, and appends rather than replaces — the
        # anchor stays exactly as the pattern module built it.
        kept.extend(self._expand_enumerated(text, kept))
        return kept

    # ------------------------------------------------------------------
    # Enumerated lists
    # ------------------------------------------------------------------

    def _expand_enumerated(self, text: str, anchors: list[Citation]) -> list[Citation]:
        added: list[Citation] = []
        for spec in self._enum_specs():
            added.extend(expand_enumerations(text, anchors, spec))
        # Two families can lay claim to the same span — an N.D.A.C. list and
        # the N.D.C.C. reading of its first three groups. Keep one cite per
        # (normalized, position).
        seen: set[tuple[str, int]] = set()
        out: list[Citation] = []
        anchored = {(c.normalized, c.position) for c in anchors}
        for cite in added:
            key = (cite.normalized, cite.position)
            if key in seen or key in anchored:
                continue
            seen.add(key)
            out.append(cite)
        return out

    def _enum_specs(self) -> list[EnumSpec]:
        def dec(cite: Citation, key: str) -> str:
            val = cite.components.get(key)
            decval = cite.components.get(f"{key}_dec")
            return f"{val}.{decval}" if decval else str(val)

        def ndcc_section_groups(c: Citation) -> list[str] | None:
            if c.cite_type != CitationType.STATUTE or "section" not in c.components:
                return None
            return [dec(c, "title"), dec(c, "chapter"), dec(c, "section")]

        def ndcc_chapter_groups(c: Citation) -> list[str] | None:
            if c.cite_type != CitationType.STATUTE or "section" in c.components:
                return None
            if "title" not in c.components:
                return None
            return [dec(c, "title"), dec(c, "chapter")]

        def ndac_groups(c: Citation) -> list[str] | None:
            if c.cite_type != CitationType.REGULATION or "part4" not in c.components:
                return None
            return [c.components[f"part{i}"] for i in range(1, 5)]

        def ndac_chapter_groups(c: Citation) -> list[str] | None:
            if c.cite_type != CitationType.REGULATION or "part4" in c.components:
                return None
            if "part3" not in c.components:
                return None
            return [c.components[f"part{i}"] for i in range(1, 4)]

        def const_groups(c: Citation) -> list[str] | None:
            # The article is Roman and is not part of the enumerable number:
            # "art. VI, §§ 2 and 6" is a list of sections within one article.
            if c.cite_type != CitationType.CONSTITUTION or "article" not in c.components:
                return None
            return [str(c.components["section"])]

        def rule_groups(c: Citation) -> list[str] | None:
            parts = c.components.get("parts")
            if c.cite_type != CitationType.COURT_RULE or not parts:
                return None
            return [".".join(str(p) for p in parts)]

        return [
            EnumSpec(3, self._build_ndcc_section, ndcc_section_groups, allow_truncated=True),
            EnumSpec(2, self._build_ndcc_chapter, ndcc_chapter_groups),
            EnumSpec(4, self._build_ndac_section, ndac_groups, allow_truncated=True),
            EnumSpec(3, self._build_ndac_chapter, ndac_chapter_groups),
            EnumSpec(1, self._build_const_section, const_groups),
            EnumSpec(1, self._build_rule, rule_groups),
        ]

    @staticmethod
    def _split_dec(group: str) -> tuple[str, str | None]:
        if "." in group:
            whole, decimal = group.split(".", 1)
            return whole, decimal
        return group, None

    def _build_ndcc_section(self, anchor, groups, raw, pos) -> Citation | None:
        (title, title_dec), (chapter, chapter_dec), (section, section_dec) = (
            self._split_dec(g) for g in groups
        )
        normalized = f"N.D.C.C. § {groups[0]}-{groups[1]}-{groups[2]}"
        url = ndcc_section_url(title, chapter, section, title_dec, chapter_dec, section_dec)
        return Citation(
            raw_text=raw,
            cite_type=CitationType.STATUTE,
            jurisdiction="nd",
            normalized=normalized,
            components={
                "title": title, "title_dec": title_dec,
                "chapter": chapter, "chapter_dec": chapter_dec,
                "section": section, "section_dec": section_dec,
            },
            sources=[Source("ndlegis", url)] if url else [],
            position=pos,
        )

    def _build_ndcc_chapter(self, anchor, groups, raw, pos) -> Citation | None:
        (title, title_dec), (chapter, chapter_dec) = (self._split_dec(g) for g in groups)
        url = ndcc_chapter_url(title, chapter, title_dec, chapter_dec)
        return Citation(
            raw_text=raw,
            cite_type=CitationType.STATUTE,
            jurisdiction="nd",
            normalized=f"N.D.C.C. ch. {groups[0]}-{groups[1]}",
            components={
                "title": title, "title_dec": title_dec,
                "chapter": chapter, "chapter_dec": chapter_dec,
            },
            sources=[Source("ndlegis", url)] if url else [],
            position=pos,
        )

    def _build_ndac_section(self, anchor, groups, raw, pos) -> Citation | None:
        p1, p2, p3, p4 = groups
        return Citation(
            raw_text=raw,
            cite_type=CitationType.REGULATION,
            jurisdiction="nd",
            normalized=f"N.D.A.C. § {p1}-{p2}-{p3}-{p4}",
            components={"part1": p1, "part2": p2, "part3": p3, "part4": p4},
            sources=[Source("ndlegis", ndac_url(p1, p2, p3))],
            position=pos,
        )

    def _build_ndac_chapter(self, anchor, groups, raw, pos) -> Citation | None:
        p1, p2, p3 = groups
        return Citation(
            raw_text=raw,
            cite_type=CitationType.REGULATION,
            jurisdiction="nd",
            normalized=f"N.D.A.C. ch. {p1}-{p2}-{p3}",
            components={"part1": p1, "part2": p2, "part3": p3},
            sources=[Source("ndlegis", ndac_url(p1, p2, p3))],
            position=pos,
        )

    def _build_const_section(self, anchor, groups, raw, pos) -> Citation | None:
        article = anchor.components.get("article")
        if not article:
            return None
        section = groups[0]
        return Citation(
            raw_text=raw,
            cite_type=CitationType.CONSTITUTION,
            jurisdiction="nd",
            normalized=f"N.D. Const. art. {article}, § {section}",
            components={"article": article, "section": section},
            sources=[Source("ndconst", nd_constitution_url(article, section))],
            position=pos,
        )

    def _build_rule(self, anchor, groups, raw, pos) -> Citation | None:
        rule_set = anchor.components.get("rule_set")
        if not rule_set:
            return None
        # nd_court_rule_url takes the parts as a LIST and joins them with "-";
        # handing it the already-joined string makes it iterate characters and
        # emit ".../ndrcivp/5-0" for Rule 50.
        parts = groups[0].split(".")
        prefix = anchor.normalized.rsplit(" ", 1)[0]
        return Citation(
            raw_text=raw,
            cite_type=CitationType.COURT_RULE,
            jurisdiction="nd",
            normalized=f"{prefix} {'.'.join(parts)}",
            components={"rule_set": rule_set, "parts": parts},
            sources=[Source("ndcourts", nd_court_rule_url(rule_set, parts))],
            position=pos,
        )

    def _match_ndcc(self, text: str, results: list[Citation]):
        for m in _NDCC_SECTION.finditer(text):
            title, title_dec = m.group(1), m.group(2)
            chapter, chapter_dec = m.group(3), m.group(4)
            section, section_dec = m.group(5), m.group(6)
            subsection = m.group(7) or None

            title_full = f"{title}.{title_dec}" if title_dec else title
            chapter_full = f"{chapter}.{chapter_dec}" if chapter_dec else chapter
            section_full = f"{section}.{section_dec}" if section_dec else section
            normalized = f"N.D.C.C. § {title_full}-{chapter_full}-{section_full}"

            url = ndcc_section_url(title, chapter, section,
                                   title_dec, chapter_dec, section_dec)
            sources = [Source("ndlegis", url)] if url else []

            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.STATUTE,
                jurisdiction="nd",
                normalized=normalized,
                components={
                    "title": title, "title_dec": title_dec,
                    "chapter": chapter, "chapter_dec": chapter_dec,
                    "section": section, "section_dec": section_dec,
                    "subsection": subsection,
                },
                pinpoint=subsection,
                sources=sources,
                position=m.start(),
            ))

        # A chapter printed under the 1943 code's name ("Chapter 27-16, NDRC
        # 1943") is that code's (nd_old_codes); only a cite that names the
        # Century Code itself is still read here.
        from jetcite.patterns.states.nd_old_codes import chapter_spans_1943
        old_spans = chapter_spans_1943(text) if "19" in text else []

        for m in _NDCC_CHAPTER.finditer(text):
            title, title_dec = m.group(1), m.group(2)
            chapter, chapter_dec = m.group(3), m.group(4)
            if old_spans and m.group(0)[:1] in "Cc" and any(
                    s <= m.start(1) < e for s, e in old_spans):
                continue
            if self._chapter_is_truncated(text, m.end()):
                continue

            title_full = f"{title}.{title_dec}" if title_dec else title
            chapter_full = f"{chapter}.{chapter_dec}" if chapter_dec else chapter
            normalized = f"N.D.C.C. ch. {title_full}-{chapter_full}"

            url = ndcc_chapter_url(title, chapter, title_dec, chapter_dec)
            sources = [Source("ndlegis", url)] if url else []

            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.STATUTE,
                jurisdiction="nd",
                normalized=normalized,
                components={
                    "title": title, "title_dec": title_dec,
                    "chapter": chapter, "chapter_dec": chapter_dec,
                },
                sources=sources,
                position=m.start(),
            ))

    @staticmethod
    def _chapter_is_truncated(text: str, end: int) -> bool:
        """Is a two-group chapter match the head of a longer number?

        A third group makes it an N.D.A.C. chapter ("chapter 43-02-05") and a
        fourth an N.D.A.C. section; neither is the N.D.C.C. chapter its first
        two groups spell. A RANGE of chapters also runs to four groups
        ("chs. 32-03.1 – 32-03.2"), and there the anchor is real, so four
        groups count as one number only when the join is a plain hyphen with
        nothing before it (a line wrap puts its whitespace after the hyphen).
        """
        if text[end:end + 1].isdigit():
            return True
        more = _CHAPTER_CONTINUES.match(text, end)
        if more is None:
            return False
        if more.group("fourth") is None:
            return True
        return more.group("sep")[:1] == "-"

    def _match_ndac(self, text: str, results: list[Citation]):
        for m in _NDAC_SECTION.finditer(text):
            p1, p2, p3, p4 = m.group(1), m.group(2), m.group(3), m.group(4)
            normalized = f"N.D.A.C. § {p1}-{p2}-{p3}-{p4}"
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.REGULATION,
                jurisdiction="nd",
                normalized=normalized,
                components={"part1": p1, "part2": p2, "part3": p3, "part4": p4},
                sources=[Source("ndlegis", ndac_url(p1, p2, p3))],
                position=m.start(),
            ))

        for m in _NDAC_CHAPTER.finditer(text):
            results.append(self._build_ndac_chapter(
                None, [m.group(1), m.group(2), m.group(3)], m.group(0), m.start()))

        for m in _NDAC_CHAPTER_BARE.finditer(text):
            # "North Dakota Century Code chapter 43-61-03" and "chapter
            # 15-47-27 of the North Dakota Century Code" name a Century Code
            # section and call it a chapter: the number printed is a section
            # number, and the Century Code has no three-group chapter. Read
            # as the section, as "N.D.C.C. ch. 43-61-03" already is.
            if not _ADMIN_CODE_AFTER.match(text, m.end()) and (
                    _CENTURY_CODE_AFTER.match(text, m.end())
                    or _CENTURY_CODE_BEFORE.search(
                        text, max(0, m.start() - 40), m.start())):
                if len(m.group(1).split(".")[0]) <= 2:
                    results.append(self._build_ndcc_section(
                        None, [m.group(1), m.group(2), m.group(3)],
                        m.group(0), m.start()))
                continue
            results.append(self._build_ndac_chapter(
                None, [m.group(1), m.group(2), m.group(3)], m.group(0), m.start()))

        for m in _NDAC_REVERSE.finditer(text):
            p1, p2, p3 = m.group(1), m.group(2), m.group(3)
            normalized = f"N.D.A.C. § {p1}-{p2}-{p3}-{m.group(4)}"
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.REGULATION,
                jurisdiction="nd",
                normalized=normalized,
                components={"part1": p1, "part2": p2, "part3": p3, "part4": m.group(4)},
                sources=[Source("ndlegis", ndac_url(p1, p2, p3))],
                position=m.start(),
            ))

        for m in _NDAC_SECTION_FWD.finditer(text):
            p1, p2, p3, p4 = m.group(1), m.group(2), m.group(3), m.group(4)
            subsection = m.group(5)
            normalized = f"N.D.A.C. § {p1}-{p2}-{p3}-{p4}"
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.REGULATION,
                jurisdiction="nd",
                normalized=normalized,
                components={"part1": p1, "part2": p2, "part3": p3, "part4": p4},
                pinpoint=f"({subsection})" if subsection else None,
                sources=[Source("ndlegis", ndac_url(p1, p2, p3))],
                position=m.start(),
            ))

    def _match_nd_const(self, text: str, results: list[Citation]):
        for m in _ND_CONST_SHORT.finditer(text):
            article, section = m.group(1).upper(), m.group(2)
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.CONSTITUTION,
                jurisdiction="nd",
                normalized=f"N.D. Const. art. {article}, § {section}",
                components={"article": article, "section": section},
                sources=[Source("ndconst", nd_constitution_url(article, section))],
                position=m.start(),
            ))

        for m in _ND_CONST_LONG.finditer(text):
            article, section = m.group(1).upper(), m.group(2)
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.CONSTITUTION,
                jurisdiction="nd",
                normalized=f"N.D. Const. art. {article}, § {section}",
                components={"article": article, "section": section},
                sources=[Source("ndconst", nd_constitution_url(article, section))],
                position=m.start(),
            ))

        # Pre-1981 (1889 numbering) forms. Article-form matches above take
        # precedence: an old-form match overlapping one is the tail of an
        # article-scoped cite ("Article VI, section 2 of the North Dakota
        # Constitution"), not an old cite.
        modern_spans = [
            (c.position, c.position + len(c.raw_text))
            for c in results
            if c.cite_type == CitationType.CONSTITUTION
        ]
        for pattern in (_ND_CONST_OLD_TRAIL, _ND_CONST_OLD_LEAD):
            for m in pattern.finditer(text):
                self._emit_old_const(m, text, results, modern_spans)

    def _emit_old_const(self, m, text, results, modern_spans):
        start, end = m.start(), m.end()
        if any(s < end and start < e for s, e in modern_spans):
            return
        # A match carrying its own N.D. marker ("N.D. Const. § 16") cannot be
        # scoped by a preceding article or federal reference — "U.S. Const.
        # art. 1, § 10, N.D. Const. § 16" is a string cite whose ND member is
        # real. The prefix guard applies only to bare/section-first forms.
        if m.group(0)[:1].lower() != "n":
            if _OLD_CONST_BAD_PREFIX.search(text, max(0, start - 30), start):
                return
        if m.group(0)[:5].lower() == "const":
            w = _WORD_BEFORE.search(text, max(0, start - 25), start)
            if w and w.group(1) in _BARE_CONST_BAD_LOWER:
                return
            cap = _CAP_WORD_BEFORE.search(text, max(0, start - 25), start)
            if cap and cap.group(1) not in _BARE_CONST_OK_PREFIX:
                return
        # (offset, number) for the lead section and any enumeration tail.
        sections = [(m.start(1), m.group(1))]
        for num in re.finditer(r'\d{1,3}', m.group(2)):
            sections.append((m.start(2) + num.start(), num.group(0)))
        if any(not 1 <= int(n) <= OLD_SECTION_MAX for _, n in sections):
            return
        for pos, n in sections:
            url = nd_constitution_old_url(n)
            results.append(Citation(
                raw_text=m.group(0) if pos == sections[0][0] else text[pos:end],
                cite_type=CitationType.CONSTITUTION,
                jurisdiction="nd",
                normalized=f"N.D. Const. § {n}",
                components={"section": n, "numbering": "1889"},
                sources=[Source("ndconst", url)] if url else [],
                position=m.start() if pos == sections[0][0] else pos,
            ))

    def _match_nd_rules(self, text: str, results: list[Citation]):
        # N.D.R.Ct. 3-part
        for m in _rule_matches(_NDRCT_3, text):
            parts = _first_groups(m, (1, 2, 3), (4, 5, 6))
            if parts[0]:
                results.append(self._rule_cite(m, "ndrct", "N.D.R.Ct.", parts))

        # N.D.R.Ct. 2-part
        for m in _rule_matches(_NDRCT_2, text):
            parts = _first_groups(m, (1, 2), (3, 4))
            if parts[0]:
                results.append(self._rule_cite(m, "ndrct", "N.D.R.Ct.", parts))

        # Admin rules 2-part
        for m in _rule_matches(_ADMIN_2, text):
            parts = _first_groups(m, (1, 2), (3, 4))
            if parts[0]:
                results.append(self._rule_cite(
                    m, "ndsupctadminr", "N.D. Sup. Ct. Admin. R.", parts))

        # Admin rules 1-part
        for m in _rule_matches(_ADMIN_1, text):
            part = m.group(1) or m.group(2)
            if part:
                results.append(self._rule_cite(
                    m, "ndsupctadminr", "N.D. Sup. Ct. Admin. R.", [part]))

        # Evidence rules
        for m in _rule_matches(_NDREV, text):
            rule = m.group(1) or m.group(2)
            if rule:
                results.append(self._rule_cite(m, "ndrev", "N.D.R.Ev.", [rule]))

        # Procedural rules (suffix pattern)
        for m in _rule_matches(_PROC_RULES, text):
            rule_num = m.group(1)
            proc_type = (m.group(2) or m.group(3)).lower()
            rule_set = _PROC_MAP.get(proc_type)
            if rule_set and rule_num:
                display = {
                    "ndrcivp": "N.D.R.Civ.P.",
                    "ndrcrimp": "N.D.R.Crim.P.",
                    "ndrappp": "N.D.R.App.P.",
                    "ndrjuvp": "N.D.R.Juv.P.",
                }.get(rule_set, rule_set)
                parts = rule_num.split(".")
                results.append(self._rule_cite(m, rule_set, display, parts))

        # Procedural rules (prefix pattern)
        for m in _rule_matches(_PROC_RULES_PREFIX, text):
            proc_type = m.group(1).lower()
            rule_num = m.group(2)
            rule_set = _PROC_MAP.get(proc_type)
            if rule_set and rule_num:
                display = {
                    "ndrcivp": "N.D.R.Civ.P.",
                    "ndrcrimp": "N.D.R.Crim.P.",
                    "ndrappp": "N.D.R.App.P.",
                    "ndrjuvp": "N.D.R.Juv.P.",
                }.get(rule_set, rule_set)
                parts = rule_num.split(".")
                results.append(self._rule_cite(m, rule_set, display, parts))

        # Professional Conduct
        for m in _rule_matches(_PROF_CONDUCT, text):
            parts = _first_groups(m, (1, 2), (3, 4))
            if parts[0]:
                results.append(self._rule_cite(
                    m, "ndrprofconduct", "N.D.R. Prof. Conduct", parts))

        # Lawyer Discipline
        for m in _rule_matches(_LAWYER_DISCIPL, text):
            parts = _first_groups(m, (1, 2), (3, 4))
            if parts[0]:
                results.append(self._rule_cite(
                    m, "ndrlawyerdiscipl", "N.D.R. Lawyer Discipl.", parts))

        # Judicial Conduct (Canon:Rule)
        for m in _rule_matches(_JUD_CONDUCT_CANON, text):
            canon = m.group(1)
            results.append(self._rule_cite(
                m, "ndcodejudconduct", "N.D. Code Jud. Conduct", [f"canon-{canon}"]))

        # Judicial Conduct (Rule X.Y)
        for m in _rule_matches(_JUD_CONDUCT_RULE, text):
            parts = [m.group(1), m.group(2)]
            results.append(self._rule_cite(
                m, "ndcodejudconduct", "N.D. Code Jud. Conduct", parts))

        # Juvenile Procedure decimal
        for m in _rule_matches(_JUV_DECIMAL, text):
            parts = _first_groups(m, (1, 2), (3, 4))
            if parts[0]:
                results.append(self._rule_cite(m, "ndrjuvp", "N.D.R.Juv.P.", parts))

        # Continuing Legal Ed.
        for m in _rule_matches(_CLE, text):
            rule = m.group(1) or m.group(2)
            if rule:
                results.append(self._rule_cite(
                    m, "ndrcontinuinglegaled", "N.D.R. Continuing Legal Ed.", [rule]))

        # Admission to Practice (decimal)
        for m in _rule_matches(_ADMISSION_DEC, text):
            parts = _first_groups(m, (1, 2), (3, 4))
            if parts[0]:
                results.append(self._rule_cite(
                    m, "admissiontopracticer", "N.D. Admission to Practice R.", parts))

        # Admission to Practice (simple)
        for m in _rule_matches(_ADMISSION, text):
            rule = m.group(1) or m.group(2)
            if rule:
                results.append(self._rule_cite(
                    m, "admissiontopracticer", "N.D. Admission to Practice R.", [rule]))

        # Lawyer Sanctions
        for m in _rule_matches(_SANCTIONS, text):
            rule = m.group(1) or m.group(2)
            if rule:
                results.append(self._rule_cite(
                    m, "ndstdsimposinglawyersanctions",
                    "N.D. Stds. Imposing Lawyer Sanctions",
                    [rule, "0"]))

        # Local Rules
        for m in _LOCAL.finditer(text):
            rule = m.group(1)
            results.append(Citation(
                raw_text=m.group(0),
                cite_type=CitationType.COURT_RULE,
                jurisdiction="nd",
                normalized=f"Local Rule {rule}",
                components={"rule_set": "local", "rule": rule},
                sources=[Source("ndcourts", nd_local_rule_url(rule))],
                position=m.start(),
            ))

        # N.D. Sup. Ct. Admin. Order (named set, then the possessive cue)
        seen_admin_order: set[int] = set()
        for pattern in (_ADMIN_ORDER, _ADMIN_ORDER_POSSESSIVE):
            for m in pattern.finditer(text):
                order = next((g for g in m.groups() if g), None)
                if not order or m.start() in seen_admin_order:
                    continue
                seen_admin_order.add(m.start())
                results.append(self._rule_cite(
                    m, "ndsupctadminorder", "N.D. Sup. Ct. Admin. Order",
                    [order]))

        # N.D.R. Proc. R. and N.D.R. Local Ct. Pr. — unlike the other rule
        # sets, these number their SECTIONS with integers and their
        # subsections with decimals ("Section 3" contains 3.1, 3.2, 3.3), so
        # "N.D.R.Proc.R. § 3.1" is a pinpoint into section 3, not a rule 3.1.
        # Normalizing to the section is what makes the cite resolve; the
        # pinpoint is preserved in components.
        for pattern, rule_set, display in (
                (_PROC_R, "ndrprocr", "N.D.R. Proc. R."),
                (_LOCAL_CT, "ndrlocalctpr", "N.D.R. Local Ct. Pr.")):
            for m in pattern.finditer(text):
                rule = m.group(1) or m.group(2)
                if not rule:
                    continue
                section, _, sub = rule.partition(".")
                cite = self._rule_cite(m, rule_set, display, [section])
                if sub:
                    cite.components["pinpoint"] = rule
                results.append(cite)

        # Judicial Conduct Commission (decimal)
        for m in _JUD_COMM_DEC.finditer(text):
            parts = _first_groups(m, (1, 2), (3, 4))
            if parts[0]:
                results.append(self._rule_cite(
                    m, "rjudconductcomm", "N.D.R. Jud. Conduct Commission", parts))

        # Judicial Conduct Commission (simple)
        for m in _JUD_COMM.finditer(text):
            rule = m.group(1) or m.group(2)
            if rule:
                results.append(self._rule_cite(
                    m, "rjudconductcomm", "N.D.R. Jud. Conduct Commission", [rule]))

        # Ltd. Practice of Law by Law Students R.
        for m in _STUDENT.finditer(text):
            results.append(self._rule_cite(
                m, "ltdpracticeoflawbylawstudentsr",
                "Ltd. Practice of Law by Law Students R.",
                [_roman_to_arabic(m.group(1))]))

        # Leading spelled-out full cites — "North Dakota Rule of Evidence
        # 201 governs." No other matcher reaches the shape: the compact
        # patterns need the abbreviated prefix, and the trailing ladder
        # needs the set named AFTER the rule number.
        for slug, display, pat in _SPELLED_LEADING:
            for m in pat.finditer(text):
                parts = [m.group(1)] + ([m.group(2)] if m.group(2) else [])
                results.append(self._rule_cite(m, slug, display, parts))

    def _rule_cite(self, m, rule_set: str, display: str,
                   parts: list[str]) -> Citation:
        parts_str = ".".join(parts)
        subdivision, raw_text = _rule_subdivision(m)
        return Citation(
            raw_text=raw_text,
            cite_type=CitationType.COURT_RULE,
            jurisdiction="nd",
            normalized=f"{display} {parts_str}",
            components={"rule_set": rule_set, "parts": parts,
                        "subdivision": subdivision},
            pinpoint=subdivision,
            sources=[Source("ndcourts", nd_court_rule_url(rule_set, parts))],
            position=m.start(),
        )


# Subdivision run attached to a rule or section number: "(b)", "(b)(1)",
# "(a)(1)(A)". Components are 1-2 digits or 1-4 letters, so a year "(2007)"
# or a prose parenthetical never reads as a subdivision.
_SUBDIVISION_RE = re.compile(r'(?:\((?:\d{1,2}|[A-Za-z]{1,4})\))+')


def _rule_subdivision(m) -> tuple[str | None, str]:
    """Subdivision written on the rule number, and the raw_text covering it.

    Suffix form ("60(b), N.D.R.Civ.P.") carries it inside the match, right
    after the number group. Prefix form ("N.D.R.Civ.P. 60(b)") ends at the
    number, so the subdivision sits just past the match and raw_text is
    extended over it — it is part of the citation as written. The
    subdivision never enters ``normalized``: 60(b) and 60(b)(1) are the
    same authority, pinned differently.
    """
    text = m.string
    number_ends = [
        m.end(i) for i in range(1, (m.lastindex or 0) + 1)
        if m.group(i) is not None and re.fullmatch(r"[\d.]+", m.group(i))
    ]
    for e in number_ends:
        sm = _SUBDIVISION_RE.match(text, e)
        if sm and sm.end() <= m.end():
            return sm.group(0), m.group(0)
    if m.group(0) and m.group(0)[-1].isdigit():
        sm = _SUBDIVISION_RE.match(text, m.end())
        if sm:
            return sm.group(0), text[m.start():sm.end()]
    return None, m.group(0)


# ---------------------------------------------------------------------------
# Rule-set marker vocabulary — bare "Rule N" short-form attribution
# Leading spelled-out full cites — "North Dakota Rule of Evidence 201".
# The "North Dakota" prefix is REQUIRED: a bare "Rules of Evidence 201" in a
# mixed brief could equally be the federal set, and an unsure reference is
# dropped, never guessed. Case-sensitive on purpose — these are proper-noun
# set names, and prose ("the rules of court") must not match. `\b` after the
# number keeps years out ("Rules of Court 2020 edition").
_SPELLED_LEADING = [
    (slug, display, re.compile(
        r"North\s+Dakota\s+" + name +
        r"\s+(?:Rules?\s+)?(\d{1,3})(?:\.(\d{1,3}))?\b"))
    for slug, display, name in (
        ("ndrcivp", "N.D.R.Civ.P.", r"Rules?\s+of\s+Civil\s+Procedure"),
        ("ndrcrimp", "N.D.R.Crim.P.", r"Rules?\s+of\s+Criminal\s+Procedure"),
        ("ndrev", "N.D.R.Ev.", r"Rules?\s+of\s+Evidence"),
        ("ndrappp", "N.D.R.App.P.", r"Rules?\s+of\s+Appellate\s+Procedure"),
        ("ndrct", "N.D.R.Ct.", r"Rules?\s+of\s+Court"),
        ("ndrjuvp", "N.D.R.Juv.P.", r"Rules?\s+of\s+Juvenile\s+Procedure"),
        ("ndrprofconduct", "N.D.R. Prof. Conduct",
         r"Rules?\s+of\s+Professional\s+Conduct"),
        ("ndcodejudconduct", "N.D. Code Jud. Conduct",
         r"Code\s+of\s+Judicial\s+Conduct"),
        ("ndrlawyerdiscipl", "N.D.R. Lawyer Discipl.",
         r"Rules?\s+for\s+Lawyer\s+Discipline"),
        ("admissiontopracticer", "N.D. Admission to Practice R.",
         r"Admission\s+to\s+Practice\s+Rules?"),
        ("ndrcontinuinglegaled", "N.D.R. Continuing Legal Ed.",
         r"Rules?\s+for\s+Continuing\s+Legal\s+Education"),
        ("ndsupctadminr", "N.D. Sup. Ct. Admin. R.",
         r"Supreme\s+Court\s+Administrative\s+Rules?"),
    )
]


# ---------------------------------------------------------------------------
# Ported from ndcourts-mcp notes.py (rule_set_markers / _SPELLED_MARKERS),
# proven on the opinion corpus in get_notes_of_decisions. A marker is any
# in-text mention of a rule set — compact prefix ("N.D.R.Civ.P.", spacing-
# tolerant) or spelled-out name ("Rules of Civil Procedure") — used by
# scanner._resolve_pin_cites to attribute a bare "Rule 60(b)" to a set.
# Canonical names match this module's normalized display prefixes so an
# attributed set can be compared against full-cite normalized forms. Federal
# sets are in the vocabulary as decoys: a bare "Rule 12" following a
# Fed. R. Civ. P. discussion must not be attributed to the ND set.


def _flex_prefix_pattern(prefix: str) -> str:
    """A regex for a rule-set prefix tolerant of spacing variants.

    'N.D.R.Civ.P.' matches 'N.D.R.Civ.P.', 'N. D. R. Civ. P.'; the spaced
    canonicals ('N.D. Sup. Ct. Admin. R.') also match their compact forms."""
    out = []
    for ch in prefix:
        if ch == ".":
            out.append(r"\.\s*")
        elif ch == " ":
            out.append(r"\s*")
        else:
            out.append(re.escape(ch))
    return "".join(out)


# Spelled-out names for the commonly narrated rule sets (the compact-dotted
# marker for every set is generated from its canonical prefix).
#
# Longest form first: rule_set_markers keeps the longer of two markers that
# start together and drops the contained one, so the state form must be
# offered alongside the bare one. Only Civ.P. carried its spelled-out state
# form; without the rest, "Rule 32(a)(8)(A) of the North Dakota Rules of
# Appellate Procedure" left "North Dakota " sitting in the trailing gap, the
# trailing rung was rejected, and a certificate of compliance — which carries
# that citation in nearly every appellate brief — yielded no rule cite at all.
_SPELLED_MARKERS = {
    "N.D.R.Civ.P.": [r"North Dakota Rules of Civil Procedure",
                     r"Rules of Civil Procedure"],
    "N.D.R.Crim.P.": [r"North Dakota Rules of Criminal Procedure",
                      r"Rules of Criminal Procedure"],
    # Briefs write "North Dakota Rule of Evidence 201" — singular.
    "N.D.R.Ev.": [r"North Dakota Rules? of Evidence",
                  r"Rules? of Evidence"],
    "N.D.R.App.P.": [r"North Dakota Rules of Appellate Procedure",
                     r"Rules of Appellate Procedure"],
    "N.D.R.Ct.": [r"North Dakota Rules of Court",
                  r"Rules of Court"],
    "N.D.R.Juv.P.": [r"North Dakota Rules of Juvenile Procedure",
                     r"Rules of Juvenile Procedure"],
    "N.D. Sup. Ct. Admin. R.": [
        r"North Dakota Supreme Court Administrative Rules?",
        r"Supreme Court Administrative Rules?",
        r"Administrative Rule"],
    # "Administrative Order" alone is ordinary prose for an AGENCY order
    # (see _ADMIN_ORDER), so only the court-owned spelled forms are markers.
    "N.D. Sup. Ct. Admin. Order": [
        r"North Dakota Supreme Court Administrative Orders?",
        r"Supreme Court Administrative Orders?"],
    "N.D.R. Prof. Conduct": [r"North Dakota Rules of Professional Conduct",
                             r"Rules of Professional Conduct"],
    "N.D. Code Jud. Conduct": [r"North Dakota Code of Judicial Conduct",
                               r"Code of Judicial Conduct"],
    "N.D.R. Lawyer Discipl.": [r"North Dakota Rules for Lawyer Discipline",
                               r"Rules for Lawyer Discipline"],
    "N.D. Admission to Practice R.": [
        r"North Dakota Admission to Practice Rules?",
        r"Admission to Practice Rules?"],
    "N.D.R. Continuing Legal Ed.": [
        r"North Dakota Rules for Continuing Legal Education",
        r"Rules for Continuing Legal Education"],
    "N.D.R. Jud. Conduct Commission": [
        r"North Dakota Rules of the Judicial Conduct Commission",
        r"Rules of the Judicial Conduct Commission"],
    "Fed. R. Civ. P.": [r"Federal Rules of Civil Procedure"],
    "Fed. R. Crim. P.": [r"Federal Rules of Criminal Procedure"],
    "Fed. R. Evid.": [r"Federal Rules of Evidence"],
    "Fed. R. App. P.": [r"Federal Rules of Appellate Procedure"],
    "Fed. R. Bankr. P.": [r"Federal Rules of Bankruptcy Procedure"],
}

_MARKER_RULE_SETS = (
    "N.D.R.Civ.P.", "N.D.R.Crim.P.", "N.D.R.Ev.", "N.D.R.App.P.",
    "N.D.R.Ct.", "N.D.R.Juv.P.", "N.D. Sup. Ct. Admin. R.",
    "N.D. Sup. Ct. Admin. Order",
    "N.D.R. Prof. Conduct", "N.D. Code Jud. Conduct",
    "N.D.R. Lawyer Discipl.", "N.D. Admission to Practice R.",
    "N.D.R. Continuing Legal Ed.", "N.D.R. Jud. Conduct Commission",
    "Fed. R. Civ. P.", "Fed. R. Crim. P.", "Fed. R. Evid.",
    "Fed. R. App. P.", "Fed. R. Bankr. P.",
)

RULE_SET_JURISDICTION = {
    prefix: ("us" if prefix.startswith("Fed.") else "nd")
    for prefix in _MARKER_RULE_SETS
}

_MARKER_PATTERNS: list[tuple[str, re.Pattern]] = [
    (canon, re.compile(pat))
    for canon in _MARKER_RULE_SETS
    for pat in [_flex_prefix_pattern(canon)] + _SPELLED_MARKERS.get(canon, [])
]


def rule_set_markers(text: str) -> list[tuple[int, int, str]]:
    """Every rule-set mention in ``text`` as (start, end, canonical_prefix),
    sorted by position. A marker fully contained in a longer one is dropped
    ('Rules of Civil Procedure' inside 'Federal Rules of Civil Procedure')."""
    hits: list[tuple[int, int, str]] = []
    for canon, pat in _MARKER_PATTERNS:
        for m in pat.finditer(text):
            hits.append((m.start(), m.end(), canon))
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    kept: list[tuple[int, int, str]] = []
    for s, e, c in hits:
        if kept and s >= kept[-1][0] and e <= kept[-1][1]:
            continue  # contained in the previous (longer) marker
        kept.append((s, e, c))
    return kept


register(4, NDMatcher())
