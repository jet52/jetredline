#!/usr/bin/env python3
"""Find the text of every case a draft cites, and say which ones have none.

Two halves of one question, answered before the review starts:

1. **What did someone supply?** A Westlaw or Lexis download is often sitting in
   the case folder: a zip of opinions, or loose files. Every folder under the
   case folder is searched for such a zip, and every file in a folder named
   ``authorities`` is treated as possibly being a cited authority. Each
   document is matched to the draft's citations by what it says it is (its own
   list of citations, its docket number), never by its filename.
2. **What is still missing?** Cases with no ndlaw text, no supplied copy, and
   nothing the web fetch could retrieve are listed, with a line ready to paste
   into Westlaw's or Lexis's get-and-print box. The caller asks the user about
   them; a review that could not read an authority should not find that out at
   the end.

A supplied opinion becomes a source file for the review page like any other,
with its reporter page breaks written ``[*N]`` so a page pin lands on its page,
and its italics kept. The service's own synopsis and headnotes are left out:
they are not the court's words and should not be mistaken for them.

Supplied files are data. Nothing in them is run, and text hidden from a reader
(hidden-text formatting, or what hidden_scan.py finds in a PDF) is dropped and
reported, never passed on.

CLI::

    supplied_opinions.py --opinion draft.md --case-dir DIR --sources-dir S
        --work-dir W --sources-meta sources.json --report coverage.json
        [--record-dir R] [--no-fetch]

Exit 0: every cited case has text. Exit 3: some do not (see MISSING lines).
Run it again after files are added; it looks at everything afresh.
"""

from __future__ import annotations

import argparse
import html
import io
import json
import re
import sys
import zipfile
from pathlib import Path

import cite_check  # puts the vendored jetcite on sys.path
from cite_check import source_path, source_trust, write_source

_DOC_EXT = {".doc", ".docx", ".rtf", ".pdf", ".txt", ".htm", ".html"}
_MAX_FILE = 100 * 1024 * 1024
_MAX_ZIP_TOTAL = 1024 * 1024 * 1024
_MAX_MEMBERS = 1000

#: Folders that never hold a supplied authority: this skill's own output, a
#: split record, tool droppings.
_SKIP_DIR = re.compile(r"^(?:\.|__pycache__$|node_modules$|record_items$)|_pdfs$")
_AUTHORITIES_DIR = re.compile(r"^(?:cited[ _-]*)?authorit(?:y|ies)$", re.IGNORECASE)
#: Pass 3D writes its page extracts into authorities/ under these names.
EXTRACT_NAME = re.compile(r"_p\d+(?:-\d+)?(?:\.\w+)?\.pdf$", re.IGNORECASE)
_VENDOR_NAME = re.compile(r"westlaw|lexis|authorit", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Documents -> text
# ---------------------------------------------------------------------------

class Unreadable(Exception):
    """A supplied file whose text could not be had; the message says why."""


_RTF_TOKEN = re.compile(
    r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|([^\\{}\r\n]+)")
_RTF_SKIP = frozenset("""fonttbl colortbl stylesheet info pict header headerl
headerr headerf footer footerl footerr footerf fldinst listtable
listoverridetable generator themedata datastore xmlnstbl latentstyles
object objdata""".split())
_RTF_CHAR = {"par": "\n\n", "line": "\n", "row": "\n\n", "cell": "\n\n",
             "sect": "\n\n", "page": "\n\n", "tab": " ", "emdash": "—",
             "endash": "–", "lquote": "‘", "rquote": "’",
             "ldblquote": "“", "rdblquote": "”", "bullet": "•",
             "emspace": " ", "enspace": " "}


def rtf_to_runs(data: bytes) -> tuple[list[tuple[str, bool, bool]], int]:
    """An RTF file as (text, italic, superscript) runs, and the number of
    characters of hidden text left out.

    Westlaw's ".doc" is RTF. Reading it here rather than through a converter
    keeps the feature working where no office suite is installed.
    """
    src = data.decode("latin-1")
    runs: list[tuple[str, bool, bool]] = []
    hidden = 0
    # skip, italic, hidden, superscript, stand-in characters after a Unicode one
    state = [False, False, False, False, 1]
    stack: list[list] = []
    drop = 0
    star = False      # just saw the "ignorable destination" mark
    i = 0

    def put(s: str) -> None:
        nonlocal hidden
        if state[0]:
            return
        if state[2]:
            hidden += len(s.strip())
            return
        if runs and runs[-1][1:] == (state[1], state[3]):
            runs[-1] = (runs[-1][0] + s, state[1], state[3])
        else:
            runs.append((s, state[1], state[3]))

    while i < len(src):
        m = _RTF_TOKEN.match(src, i)
        if not m:
            i += 1
            continue
        i = m.end()
        word, num, hexa, symbol, brace, text = m.groups()
        if brace == "{":
            stack.append(state[:])
            star = False
        elif brace == "}":
            if stack:
                state = stack.pop()
            star = False
        elif text is not None:
            if drop:
                cut = min(drop, len(text))
                text, drop = text[cut:], drop - cut
            star = False
            put(text)
        elif hexa:
            if drop:
                drop -= 1
            else:
                put(bytes([int(hexa, 16)]).decode("cp1252", "replace"))
        elif symbol:
            if symbol == "*":
                star = True
            elif symbol == "~":
                put(" ")
            elif symbol == "_":
                put("-")
            elif symbol in "\\{}":
                put(symbol)
        elif word:
            n = int(num) if num else None
            if word in _RTF_SKIP or (star and word != "fldrslt"):
                state[0] = True
            elif word == "bin" and n:
                i += n
            elif word == "u" and n is not None:
                put(chr(n % 65536))
                drop = state[4]
            elif word == "uc" and n is not None:
                state[4] = n
            elif word == "i":
                state[1] = n != 0
            elif word == "v":
                state[2] = n != 0
            elif word == "super":
                state[3] = n != 0
            elif word == "nosupersub":
                state[3] = False
            elif word == "plain":
                state[1] = state[2] = state[3] = False
            elif word in _RTF_CHAR:
                put(_RTF_CHAR[word])
            star = False
    # A character outside the BMP arrives as two surrogates.
    runs = [(s.encode("utf-16", "surrogatepass").decode("utf-16", "replace"), a, b)
            for s, a, b in runs]
    return runs, hidden


def docx_to_runs(data: bytes) -> tuple[list[tuple[str, bool, bool]], int]:
    """A .docx body as (text, italic, superscript) runs, hidden text left out."""
    from defusedxml import ElementTree as ET
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    runs: list[tuple[str, bool, bool]] = []
    hidden = 0

    def on(props, tag: str) -> bool:
        el = props.find(w + tag) if props is not None else None
        return el is not None and el.get(w + "val", "1") not in ("0", "false", "none")

    for p in root.iter(w + "p"):
        for r in p.iter(w + "r"):
            props = r.find(w + "rPr")
            text = "".join(
                t.text or "" if t.tag == w + "t" else " " if t.tag == w + "tab"
                else "\n" if t.tag == w + "br" else "" for t in r)
            if on(props, "vanish"):
                hidden += len(text.strip())
                continue
            va = props.find(w + "vertAlign") if props is not None else None
            runs.append((text, on(props, "i"),
                         va is not None and va.get(w + "val") == "superscript"))
        runs.append(("\n\n", False, False))
    return runs, hidden


def runs_to_text(runs: list[tuple[str, bool, bool]]) -> str:
    """Runs as markdown: italics as *text*, note references as [n1]."""
    out = []
    for text, italic, sup in runs:
        core = text.strip()
        if sup and re.fullmatch(r"\w{1,3}", core):
            out.append(f"[n{core}]")
        elif italic and core and "\n\n" not in core and "*" not in core:
            lead = text[:len(text) - len(text.lstrip())]
            out.append(f"{lead}*{core}*{text[len(text.rstrip()):]}")
        else:
            out.append(text)
    t = "".join(out).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\s*\n\s*\n\s*", "\n\n", t).strip()


def read_document(name: str, data: bytes) -> tuple[str, int]:
    """(text, hidden characters dropped) of a supplied non-PDF file."""
    head = data[:512].lstrip()
    if head.startswith(b"{\\rtf"):
        runs, hidden = rtf_to_runs(data)
        return runs_to_text(runs), hidden
    if head.startswith(b"PK"):
        try:
            runs, hidden = docx_to_runs(data)
        except Exception as e:
            raise Unreadable(f"not a readable .docx ({type(e).__name__})") from e
        return runs_to_text(runs), hidden
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        raise Unreadable("old binary Word format; save it as .docx, .rtf, or PDF")
    text = data.decode("utf-8", "replace")
    if head[:1] == b"<" or name.lower().endswith((".htm", ".html")):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(text, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        text = html.unescape(soup.get_text("\n\n"))
    return text.strip(), 0


# ---------------------------------------------------------------------------
# What a document is
# ---------------------------------------------------------------------------

def cite_key(s: str) -> str:
    """A citation reduced to what identifies it, whatever the house style:
    "999 Ill.App.3d 501" and "999 Ill. App. 3d 501" are one."""
    s = re.sub(r"[\s.,'’*]", "", s).lower()
    return s.replace("wnapp", "washapp").replace("wn2d", "wash2d")


_ALL_CITES = re.compile(r"\n\**All Citations\**\s*\n+([^\n]+)")
_DOCKET = re.compile(r"\bNos?\.\s*([A-Z0-9][\w:.–-]{3,})", re.IGNORECASE)


def vendor_of(text: str) -> str | None:
    tail = text[-3000:]
    if (_ALL_CITES.search(text) or "Thomson Reuters" in tail
            or "Only the Westlaw citation is currently available" in text[:3000]):
        return "Westlaw"
    if "LexisNexis" in tail or re.search(r"\bLEXIS \d", text[:3000]):
        return "Lexis"
    return None


def own_citations(text: str, vendor: str | None) -> list[str]:
    """The citations a document gives for itself, as printed.

    Westlaw ends with "All Citations"; Lexis lists them under the caption,
    separated by bars. Any other opinion is judged by its first page, where a
    citation to itself may stand and citations to others seldom do.
    """
    m = _ALL_CITES.search(text)
    if m:
        # Commas separate cites and also sit inside a few ("Serv. 10,529").
        return [c.strip(" *") for c in re.split(r",\s+(?=\d)", m.group(1)) if c.strip(" *")]
    if vendor == "Westlaw":
        return [text.lstrip(" *\n").split("\n", 1)[0].strip(" *")]
    if vendor == "Lexis":
        lines = [ln for ln in text[:3000].split("\n") if "|" in ln or "LEXIS" in ln]
        return [c.strip(" *;") for ln in lines[:4] for c in re.split(r"[|;]", ln)
                if re.search(r"\d", c)]
    from jetcite import scan_text
    return [c.normalized for c in scan_text(text[:900], resolve=False)
            if c.cite_type.value == "case"]


def docket_numbers(text: str) -> set[str]:
    return {re.sub(r"[–—]", "-", d).rstrip(".:").lower()
            for d in _DOCKET.findall(text) if re.search(r"\d.*\d.*\d", d)}


# ---------------------------------------------------------------------------
# A database print -> source text
# ---------------------------------------------------------------------------

_BODY_START = re.compile(
    r"\n\**(?:(?:(?:PUBLISHED|UNPUBLISHED|MEMORANDUM|PER CURIAM)\s+)?OPINION(?: OF THE COURT)?"
    r"|Opinion|ORDER|PER CURIAM\.?|[A-Z][A-Z .'’–-]+, (?:[CPA]\.\s?)*J\.)\**\s*\n")
# A page break in running text: "*778", "**18". Not "at *7", which cites one.
_STAR = re.compile(r"(?<![*\w\[])(?<!\bat )(\*{1,3})(\d{1,5})(?=[\s¶\[])")
_LEXIS_STAR = re.compile(r"\[(\*{1,3})(\d{1,5})\]")


def opinion_text(text: str, vendor: str | None) -> str:
    """The court's opinion and its notes, without the service's own matter."""
    if vendor == "Westlaw":
        end = _ALL_CITES.search(text)
        body, tail = (text[:end.start()], text[end.end():]) if end else (text, "")
        counsel = body.find("Attorneys and Law Firms")
        m = _BODY_START.search(body, max(counsel, 0))
        if m:
            body = body[m.start():]
        elif counsel >= 0:
            body = body[counsel:]
        note = re.search(r"\n\**Footnotes\**\s*\n", tail)
        notes = tail[note.end():] if note else ""
        notes = re.split(r"\n\**End of Document", "\n" + notes)[0].strip()
        return body.strip() + (f"\n\n## Footnotes\n\n{notes}" if notes else "")
    if vendor == "Lexis":
        m = re.search(r"\n\**(?:Opinion by|Opinion)\**:?", text)
        body = text[m.start():] if m else text
        return re.split(r"\n\**End of Document", body)[0].strip()
    return text.strip()


def _case_parts(cite: str):
    from jetcite import scan_text
    for c in scan_text(cite, resolve=False):
        if c.cite_type.value == "case":
            return c
    return None


def star_levels(body: str, cites: list[str], vendor: str | None) -> dict[int, str]:
    """Which reporter each star level pages: {1: "Ill. App. 3d", 2: "N.E.2d"}.

    The levels follow no fixed order, so each is given to the citation whose
    first page lies closest below its first number.
    """
    pat = _LEXIS_STAR if vendor == "Lexis" else _STAR
    first: dict[int, int] = {}
    for m in pat.finditer(body):
        first.setdefault(len(m.group(1)), int(m.group(2)))
    pages = {}
    for c in cites:
        p = _case_parts(c)
        rep = p and p.components.get("reporter")
        if rep:
            database = rep == "WL" or rep.endswith("LEXIS")
            pages[rep] = 1 if database else int(p.components["page"])
    out: dict[int, str] = {}
    for level, n in sorted(first.items()):
        near = [(n - pg, rep) for rep, pg in pages.items()
                if rep not in out.values() and 0 <= n - pg < 400]
        if near:
            out[level] = min(near)[1]
    return out


def source_markdown(title: str, body: str, cites: list[str], vendor: str | None,
                    reporter: str | None) -> str:
    """A supplied opinion as a source file, paged by ``reporter``.

    That reporter's breaks become [*N], which the review page anchors page pins
    on; another reporter's are named ([N.E.2d 18]) so the two cannot be taken
    for each other.
    """
    levels = star_levels(body, cites, vendor)
    lead = reporter if reporter in levels.values() else levels.get(1)

    def mark(m: re.Match) -> str:
        rep = levels.get(len(m.group(1)))
        if rep == lead or rep is None:
            return f"[*{m.group(2)}]"
        return f"[{rep} {m.group(2)}]"

    body = (_LEXIS_STAR if vendor == "Lexis" else _STAR).sub(mark, body)
    # A cited star page would otherwise open an italic run.
    body = re.sub(r"\bat \*(?=\d)", "at ∗", body)
    # ¶ numbers at the head of a paragraph, after any page break.
    body = re.sub(r"(^|\n)((?:\[[^\]\n]*\d\]\s*)*)\[?¶\s*(\d+)\]?(?=[\s.])",
                  r"\1\2[¶\3]", body)
    return (f"# {title}\n\n**Citations:** {'; '.join(cites)}\n\n**Source:** "
            f"{vendor or 'copy'} supplied for this review (opinion and footnotes)"
            f"\n\n---\n\n{body}\n")


# ---------------------------------------------------------------------------
# Finding the files
# ---------------------------------------------------------------------------

def _is_record_dir(d: Path) -> bool:
    n = 0
    for p in d.iterdir():
        n += bool(re.match(r"R\d+\b", p.name))
        if n >= 3:
            return True
    return False


def walk(case_dir: Path, record_dir: Path | None):
    """(path, inside an authorities folder, inside the record) for each file."""
    def visit(d: Path, auth: bool, record: bool):
        try:
            entries = sorted(d.iterdir())
        except OSError:
            return
        record = record or (record_dir is not None and d.resolve() == record_dir) \
            or (not auth and d != case_dir and _is_record_dir(d))
        for p in entries:
            if p.is_symlink():
                continue
            if p.is_dir():
                if not _SKIP_DIR.search(p.name):
                    yield from visit(p, auth or bool(_AUTHORITIES_DIR.match(p.name)), record)
            elif p.is_file():
                yield p, auth, record
    yield from visit(case_dir, bool(_AUTHORITIES_DIR.match(case_dir.name)), False)


def _has_vendor_mark(data: bytes) -> bool:
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                data = b"".join(z.read(n) for n in z.namelist()
                                if n.startswith("word/") and n.endswith(".xml"))
        except (zipfile.BadZipFile, OSError, KeyError, RuntimeError):
            return False
    return b"Thomson Reuters" in data or b"LexisNexis" in data


def _zip_members(path: Path, work: Path, log: list[str], trusted: bool) -> list[Path]:
    """Unpack a zip of authorities into its own new folder; [] if it is not one.

    Member names are never used as paths: only a cleaned basename is kept, so
    no entry can write outside the folder.
    """
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        log.append(f"{path.name}: not a readable zip ({type(e).__name__})")
        return []
    out: list[Path] = []
    with z:
        infos = [i for i in z.infolist() if not i.is_dir()
                 and Path(i.filename).suffix.lower() in _DOC_EXT]
        if not infos:
            return []
        if not trusted and not _VENDOR_NAME.search(path.name):
            probe = next((i for i in infos if i.file_size <= _MAX_FILE
                          and Path(i.filename).suffix.lower() in (".doc", ".docx", ".rtf")), None)
            try:
                if probe is None or not _has_vendor_mark(z.read(probe)):
                    return []
            except (RuntimeError, zipfile.BadZipFile, NotImplementedError):
                return []
        stem, n = re.sub(r"[^\w-]+", "_", path.stem)[:60], 1
        dest = work / stem
        while dest.exists():
            n += 1
            dest = work / f"{stem}_{n}"
        dest.mkdir(parents=True)
        total = 0
        for k, info in enumerate(infos):
            total += info.file_size
            if k >= _MAX_MEMBERS or info.file_size > _MAX_FILE or total > _MAX_ZIP_TOTAL:
                log.append(f"{path.name}: stopped at {info.filename!r} "
                           "(too large, or too many files)")
                break
            base = re.sub(r"[^\w .,()&'-]+", "_",
                          Path(info.filename.replace("\\", "/")).name).lstrip(".")
            target = dest / (base or f"file{k}")
            if target.exists():
                target = dest / f"{k}_{target.name}"
            try:
                target.write_bytes(z.read(info))
            except (RuntimeError, zipfile.BadZipFile, NotImplementedError) as e:
                log.append(f"{path.name}: {info.filename!r} could not be unpacked ({e})")
                continue
            out.append(target)
    return out


def find_documents(case_dir: Path, work: Path, record_dir: Path | None,
                   exclude: set[Path]) -> tuple[list[dict], list[str], list[str]]:
    """Supplied files: [{path, origin}], the zips opened, and problems met."""
    docs, zips, log = [], [], []
    for p, auth, record in walk(case_dir, record_dir):
        ext = p.suffix.lower()
        if p.resolve() in exclude or work in p.resolve().parents:
            continue
        if ext == ".zip":
            members = _zip_members(p, work, log, trusted=auth)
            if members:
                zips.append(str(p))
                docs += [{"path": m, "origin": f"{p.name} > {m.name}"} for m in members]
            continue
        if ext not in _DOC_EXT or record:
            continue
        if auth:
            if not EXTRACT_NAME.search(p.name):
                docs.append({"path": p, "origin": str(p.relative_to(case_dir))})
        elif ext in (".doc", ".docx", ".rtf") and p.stat().st_size <= _MAX_FILE \
                and _has_vendor_mark(p.read_bytes()):
            # A loose download in the main folder. A PDF there is Pass 3D's.
            docs.append({"path": p, "origin": str(p.relative_to(case_dir))})
    return docs, zips, log


# ---------------------------------------------------------------------------
# The draft's cases
# ---------------------------------------------------------------------------

def cited_cases(draft: str) -> list[dict]:
    """Each case the draft cites, its parallel citations gathered."""
    from jetcite import scan_text
    from jetcite.cleanup import preprocess_document_text
    text = preprocess_document_text(draft)
    cites = [c for c in scan_text(draft, resolve=False) if c.cite_type.value == "case"]
    by = {c.normalized: c for c in cites}
    seen: set[str] = set()
    out = []
    for c in cites:
        if c.normalized in seen:
            continue
        group, todo = [], [c.normalized]
        while todo:
            n = todo.pop()
            if n in seen or n not in by:
                continue
            seen.add(n)
            group.append(by[n])
            todo += by[n].parallel_cites
        group.sort(key=lambda g: g.position)
        marks = re.findall(r"\[?¶\s*(\d+)\]", text[:group[0].position])
        before = text[max(0, group[0].position - 120):group[0].position]
        out.append({
            "name": next((g.antecedent_name for g in group if g.antecedent_name), None),
            "cites": [g.normalized for g in group],
            "para": marks[-1] if marks else None,
            "position": group[0].position,
            "dockets": sorted(docket_numbers(before)),
            "_group": group,
        })
    return out


def _pdf_pages(path: Path) -> tuple[list[str], int]:
    """Page texts and the number of concealed passages (-1: not scanned)."""
    try:
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz  # older PyMuPDF
        import hidden_scan
    except ImportError as e:
        raise Unreadable("PyMuPDF is not installed") from e
    _record, review = hidden_scan.scan_pdf(path)
    if review.scanned and review.spans:
        return [], len(review.spans)
    try:
        with fitz.open(path) as doc:
            return [pg.get_text() for pg in doc], 0 if review.scanned else -1
    except Exception as e:
        raise Unreadable(f"PDF could not be opened ({type(e).__name__})") from e


def _fold(s: str) -> str:
    s = s.translate(str.maketrans("’‘“”–—", "''\"\"--"))
    return re.sub(r"\s+", " ", s).lower()


def _quoted_page(draft: str, case: dict, pages: list[str]) -> tuple[int, str] | None:
    """The PDF page holding the quotation this case is cited for."""
    from cite_review import _draft_quote_runs
    pos = case["position"]
    para = max(draft.rfind("\n\n", 0, pos), 0)
    runs = [q for q in _draft_quote_runs(draft, para, pos) if len(q.split()) >= 4]
    # The quotation nearest the citation is the one it supports.
    runs.sort(key=lambda q: draft.rfind(q, para, pos), reverse=True)
    for q in runs:
        for n, t in enumerate(pages, 1):
            if _fold(q) in _fold(t):
                return n, q
    return None


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def match_case(doc: dict, cases: list[dict]) -> dict | None:
    keys = {cite_key(c) for c in doc["cites"]}
    for case in cases:
        if keys & {cite_key(c) for c in case["cites"]}:
            return case
    for case in cases:
        if set(case["dockets"]) & doc["dockets"]:
            return case
    return None


def collect(opinion: Path, case_dir: Path, sources_dir: Path, work_dir: Path,
            meta_path: Path, record_dir: Path | None = None,
            fetch: bool = True) -> dict:
    from jetcite.cleanup import preprocess_document_text
    draft = opinion.read_text(encoding="utf-8")
    pp = preprocess_document_text(draft)
    cases = cited_cases(draft)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}

    docs, zips, problems = find_documents(
        case_dir, work_dir, record_dir.resolve() if record_dir else None,
        {opinion.resolve()})
    used, unused, unreadable = [], [], []
    for d in docs:
        path: Path = d["path"]
        pages: list[str] = []
        try:
            if path.stat().st_size > _MAX_FILE:
                raise Unreadable("larger than 100 MB")
            if path.suffix.lower() == ".pdf":
                pages, concealed = _pdf_pages(path)
                if concealed > 0:
                    raise Unreadable(f"{concealed} passage(s) of concealed text; not read")
                if concealed < 0:
                    problems.append(f"{d['origin']}: not scanned for concealed text")
                text = "\n\n".join(pages)
                if len(text.strip()) < 200:
                    raise Unreadable("no text layer; run OCR on it")
            else:
                text, dropped = read_document(path.name, path.read_bytes())
                if dropped:
                    problems.append(f"{d['origin']}: {dropped} character(s) of hidden "
                                    "text left out")
        except (Unreadable, OSError) as e:
            unreadable.append({"file": d["origin"], "path": str(path), "reason": str(e)})
            continue
        d["vendor"] = vendor_of(text)
        d["cites"] = own_citations(text, d["vendor"])
        d["dockets"] = docket_numbers(text[:2500])
        case = match_case(d, cases)
        if case is None:
            title = next((ln.strip(" *#") for ln in text.split("\n")
                          if len(ln.strip(" *#")) > 8), path.stem)
            entry = {"file": d["origin"], "path": str(path), "opens_with": title[:120],
                     "service": d["vendor"], "cites": d["cites"][:4]}
            if not pages:
                out = work_dir / "text" / f"{path.stem}.txt"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(text, encoding="utf-8")
                entry["text"] = str(out)
            unused.append(entry)
            continue

        if pages:
            hit = _quoted_page(pp, case, pages)
            for n in case["cites"]:
                e = meta.setdefault(n, {"case_name": case["name"], "via": "local"})
                e["pdf"] = (str(path.relative_to(case_dir))
                            if path.is_relative_to(case_dir) else str(path))
                if hit:
                    e["page"], e["quote"] = hit
        else:
            body = opinion_text(text, d["vendor"])
            for g in case["_group"]:
                out = source_path(g.normalized, sources_dir)
                if out.is_file() and source_trust(out)["origin"] == "ndlaw-corpus":
                    continue      # the corpus copy carries its corrections
                write_source(out, source_markdown(
                    case["name"] or path.stem, body, d["cites"], d["vendor"],
                    g.components.get("reporter")),
                    {"citation": g.normalized, "origin": "supplied",
                     "label": d["vendor"] or "Supplied copy", "file": d["origin"]})
        used.append({"file": d["origin"], "path": str(path), "service": d["vendor"],
                     "case": case["cites"][0]})
        case.setdefault("supplied", []).append(d["vendor"] or "copy")

    if fetch:
        # Only what is still without text; a supplied copy is never replaced.
        cite_check.scan_opinion(draft, sources_dir=sources_dir, fetch_missing=True)

    for case in cases:
        case["text"] = _text_source(case, sources_dir, meta)
        case.pop("_group")
    if meta:
        meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"cases": cases, "missing": [c for c in cases if not c["text"]],
            "used": used, "unused": unused, "unreadable": unreadable,
            "zips": zips, "problems": problems}


def _text_source(case: dict, sources_dir: Path, meta: dict) -> str | None:
    """Where a reviewer will be able to read this case, or None."""
    if case.get("supplied"):
        return ", ".join(dict.fromkeys(case["supplied"]))
    for g in case["_group"]:
        p = source_path(g.normalized, sources_dir)
        if p.is_file():
            origin = source_trust(p)["origin"]
            return {"ndlaw-corpus": "ndlaw", "web-fetch": "web"}.get(origin, origin)
    for g in case["_group"]:
        if any(s.name == "official_pdf" for s in g.sources):
            return "official PDF"
        # The page can frame ndlaw.org and ndcourts.gov itself.
        if g.jurisdiction == "nd" or meta.get(g.normalized, {}).get("via") == "ndlaw":
            return "link"
    return None


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--opinion", required=True, type=Path)
    ap.add_argument("--case-dir", required=True, type=Path)
    ap.add_argument("--sources-dir", required=True, type=Path)
    ap.add_argument("--work-dir", required=True, type=Path,
                    help="where zips are unpacked: a folder under the run's "
                         "temp directory")
    ap.add_argument("--sources-meta", required=True, type=Path,
                    help="the sources.json ndlaw_export.py wrote; PDF copies are "
                         "added to it (created if absent)")
    ap.add_argument("--report", required=True, type=Path)
    ap.add_argument("--record-dir", type=Path)
    ap.add_argument("--no-fetch", action="store_true",
                    help="do not try the web for cases still without text")
    a = ap.parse_args(argv)
    a.sources_dir.mkdir(parents=True, exist_ok=True)
    a.work_dir.mkdir(parents=True, exist_ok=True)
    rep = collect(a.opinion, a.case_dir.resolve(), a.sources_dir, a.work_dir.resolve(),
                  a.sources_meta, a.record_dir, fetch=not a.no_fetch)
    a.report.write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")

    for z in rep["zips"]:
        print(f"ZIP {z}")
    for u in rep["used"]:
        print(f"SUPPLIED [{u['service'] or 'copy'}] {u['case']} <- {u['file']}")
    for u in rep["unused"]:
        print(f"UNMATCHED {u['file']} -- opens with {u['opens_with']!r}")
    for u in rep["unreadable"]:
        print(f"UNREADABLE {u['file']} -- {u['reason']}")
    for p in rep["problems"]:
        print(f"NOTE {p}")
    for c in rep["missing"]:
        where = f"¶ {c['para']} " if c["para"] else ""
        print(f"MISSING {where}{c['name'] or '(no name found)'}, {', '.join(c['cites'])}")
    if rep["missing"]:
        print("GET_AND_PRINT " + "; ".join(c["cites"][0] for c in rep["missing"]))
    print(f"AUTHORITIES cited={len(rep['cases'])} "
          f"with_text={len(rep['cases']) - len(rep['missing'])} "
          f"missing={len(rep['missing'])}")
    return 3 if rep["missing"] else 0


if __name__ == "__main__":
    sys.exit(main())
