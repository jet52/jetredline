#!/usr/bin/env python3
"""Find a string in PDFs (or their extracted text) and report page numbers.

Exists so fact-checking and brief-matching passes stop writing throwaway
page-grep scripts into the scratchpad. An ad-hoc script produces a different
command line every run, which no permission rule can match; this one is a
fixed, allowlistable entry point.

Text comes from an adjacent `<file>.txt` when one is present (passes are told
to extract once and reuse), else from `pdftotext -layout` if poppler is
installed, else from pypdf. Pages are 1-indexed and counted by form feed, so a
hit's page number lines up with `pdftotext` output and with a PDF viewer.

Usage:
    pdf_page_grep.py PATTERN FILE [FILE ...]           # substring, case-insensitive
    pdf_page_grep.py -e 'R\\d+' FILE                    # regex
    pdf_page_grep.py -w continuance order.pdf brief.pdf # whole word
    pdf_page_grep.py --context 60 "summary judgment" order.pdf
    pdf_page_grep.py --json stipulation *.pdf           # machine-readable
    pdf_page_grep.py --batch queries.json [FILE ...]    # many searches, one call
    pdf_page_grep.py stipulation /case/record-dir       # every PDF in a directory

FILE may be a directory: it stands for the PDFs directly inside it.  An OCR
copy (X.ocr.pdf) is skipped when X.pdf is searched too.  Run this script with
a python interpreter; it is not installed as an executable.

Output (default), one line per hit:
    order.pdf:3: ...the parties filed a written stipulation...

Batch mode runs every search a block of claims needs in ONE call, so a pass
spends one turn where it used to spend a dozen.  The batch file (or "-" for
stdin) is a JSON array of queries:

    [{"id": "c4",  "pattern": "motion to suppress", "files": ["R45 - Motion.pdf"]},
     {"id": "c5",  "pattern": "(continu|reschedul)", "regex": true,
      "context": 200, "max_per_file": 3},
     {"id": "c5b", "pattern": "waive", "word": true}]

"pattern" is required.  "files" defaults to the FILE arguments on the command
line; "regex", "word", "case_sensitive", "context" and "max_per_file" default
to the command-line options.  Each query prints a header line and its hits:

    == c4: "motion to suppress" -- 2 hits in 1 of 1 files
    R45 - Motion.pdf:1: ...files this motion to suppress the...
    == c5b: "waive" -- no hits in 6 files

A query's hits are cut off at --max-chars (default 3000) with a line saying
how many were left out, so one loose pattern cannot flood the output.  "no
hits" is printed for every query that found nothing: it is a finding, and it
must be visible.

Exit status: 0 if at least one hit, 1 if none, 2 on a usage or read error
(in batch mode: 0 if any query hit, 2 if any file or pattern was unusable).

An unreadable file is status 2 even when other files produced hits, because
"1" means "searched everything, found nothing" — the finding a fact-checking
pass acts on. A mistyped path must never be able to say that.
"""

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path


def _from_sidecar(pdf: Path):
    """Text from an adjacent .txt (or .ocr.txt), or None."""
    for candidate in (pdf.with_suffix(".txt"), pdf.with_suffix(".ocr.txt")):
        if candidate.exists():
            try:
                return candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
    return None


def _from_pdftotext(pdf: Path):
    if not shutil.which("pdftotext"):
        return None
    try:
        r = subprocess.run(["pdftotext", "-layout", str(pdf), "-"],
                           capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.decode("utf-8", errors="replace")


def _from_pypdf(pdf: Path):
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(pdf))
        return "\f".join((p.extract_text() or "") for p in reader.pages)
    except Exception:
        return None


def _without_concealed(pdf: Path, text):
    """``text`` minus passages a reader of the page cannot see.

    A sidecar written by pdf_text_sidecars.py is already redacted. This covers
    the PDF searched with no sidecar: both extractors above return invisible
    text exactly as they return visible text, and a snippet printed from it
    would put a concealed passage in front of the model.
    """
    if not text:
        return text
    try:
        import pdf_text_sidecars as sidecars
    except ImportError:
        return text
    _record, review = sidecars._scan(pdf, pdf)
    cleaned, removed = sidecars._redact(text, review)
    if removed:
        print(f"pdf_page_grep: {pdf.name}: {removed} concealed passage(s) "
              f"left out of the search (run hidden_scan.py to report them)",
              file=sys.stderr)
    return cleaned


# A text file written by another tool (record-fetch) marks pages with a line
# "[[page N]]" instead of a form feed.
_PAGE_MARK_RE = re.compile(r"^\[\[page (\d+)\]\][ \t]*\n?", re.M)


def split_pages(text: str) -> list:
    """Page texts, 1-indexed by position.

    Pages are separated by form feeds (pdftotext, pdf_text_sidecars.py) or,
    in a file with none, introduced by "[[page N]]" lines.  Without either
    the whole text is page 1, which is all that can honestly be said.
    """
    if "\f" in text:
        return text.split("\f")
    marks = list(_PAGE_MARK_RE.finditer(text))
    if not marks:
        return [text]
    by_number = {}
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        number = int(mark.group(1))
        by_number[number] = by_number.get(number, "") + text[mark.end():end]
    pages = [by_number.get(n, "") for n in range(1, max(by_number) + 1)]
    lead = text[:marks[0].start()]
    if lead.strip():          # e.g. the "text withheld" notice
        pages[0] = lead + pages[0]
    return pages


def pages_of(pdf: Path):
    """List of page texts (1-indexed by position), or None if unreadable.

    A PDF with no text layer yields pages that are empty rather than an error;
    the caller reports "no hits", and the OCR ladder in the pass instructions
    is what recovers such a file.
    """
    text = _from_sidecar(pdf)
    if text is None and pdf.suffix.lower() == ".pdf":
        text = _from_pdftotext(pdf) or _from_pypdf(pdf)
        text = _without_concealed(pdf, text)
    if text is None and pdf.suffix.lower() != ".pdf":
        try:
            text = pdf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    if text is None:
        return None
    return split_pages(text)


def compile_matcher(pattern, regex, word, case_sensitive):
    """Compiled matcher; raises re.error on a bad pattern."""
    flags = 0 if case_sensitive else re.IGNORECASE
    if not regex:
        pattern = re.escape(pattern)
    if word:
        pattern = rf"\b(?:{pattern})\b"
    return re.compile(pattern, flags)


def build_matcher(pattern, regex, word, case_sensitive):
    try:
        return compile_matcher(pattern, regex, word, case_sensitive)
    except re.error as exc:
        print(f"pdf_page_grep: bad pattern: {exc}", file=sys.stderr)
        raise SystemExit(2)


def normalize(page_text):
    """Collapse all whitespace runs to single spaces.

    Searching happens against this, not the raw page. `pdftotext -layout` pads
    with spaces and wraps lines mid-sentence, so a two-word phrase routinely
    straddles a line break and a literal substring search for it finds
    nothing -- while the words are plainly there. That failure is silent
    and reads as "the record doesn't say this", which is exactly the wrong
    conclusion for a fact-checking pass to reach. Use --raw when line structure
    actually matters.
    """
    return " ".join(page_text.split())


def snippet(page_text, match, context):
    start = max(0, match.start() - context)
    end = min(len(page_text), match.end() + context)
    text = " ".join(page_text[start:end].split())
    return ("..." if start else "") + text + ("..." if end < len(page_text) else "")


def search(pages, matcher, context, max_per_file, raw):
    """Hits in one file's pages: ([(page, snippet)], cut_off)."""
    hits = []
    for number, raw_page in enumerate(pages, 1):
        page_text = raw_page if raw else normalize(raw_page)
        for match in matcher.finditer(page_text):
            if len(hits) >= max_per_file:
                return hits, True
            hits.append((number, snippet(page_text, match, context)))
    return hits, False


def expand_files(names) -> list:
    """The files to search, from FILE arguments or a query's "files".

    A directory stands for the PDFs directly inside it, so a caller need not
    build a file list in the shell (where names with spaces come apart).  An
    OCR copy, `X.ocr.pdf`, is left out when `X.pdf` is also being searched:
    X's text already comes from the OCR copy, and searching both reports
    every hit twice.
    """
    out = []
    for name in names:
        path = Path(str(name))
        if path.is_dir():
            out.extend(str(p) for p in sorted(path.glob("*.pdf")))
        else:
            out.append(str(name))
    have = set(out)
    kept, seen = [], set()
    for name in out:
        if name in seen:
            continue
        seen.add(name)
        if name.endswith(".ocr.pdf") and name[:-len(".ocr.pdf")] + ".pdf" in have:
            continue
        kept.append(name)
    return kept


def run_batch(args, default_files) -> int:
    """Run every query in the batch file; print grouped results."""
    try:
        source = (sys.stdin.read() if args.batch == "-"
                  else Path(args.batch).read_text(encoding="utf-8"))
        queries = json.loads(source)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"pdf_page_grep: cannot read batch {args.batch}: {exc}",
              file=sys.stderr)
        return 2
    if not isinstance(queries, list) or not queries:
        print("pdf_page_grep: batch must be a non-empty JSON array",
              file=sys.stderr)
        return 2

    cache = {}        # path -> pages, or None when unreadable
    unreadable = []
    any_hit = False
    bad = False
    records = []

    def pages_cached(path):
        if path not in cache:
            cache[path] = pages_of(Path(path))
            if cache[path] is None:
                unreadable.append(path)
        return cache[path]

    for n, q in enumerate(queries, 1):
        if isinstance(q, str):
            q = {"pattern": q}
        if not isinstance(q, dict) or not q.get("pattern"):
            print(f"== q{n}: not a query (needs a \"pattern\")")
            bad = True
            continue
        qid = str(q.get("id") or f"q{n}")
        pattern = q["pattern"]
        files = q.get("files") or default_files
        if isinstance(files, str):
            files = [files]
        files = expand_files(files)
        if not files:
            print(f"== {qid}: {json.dumps(pattern, ensure_ascii=False)} -- "
                  f"no files named in the query or on the command line")
            bad = True
            continue
        try:
            matcher = compile_matcher(
                pattern, q.get("regex", args.regex), q.get("word", args.word),
                q.get("case_sensitive", args.case_sensitive))
        except re.error as exc:
            print(f"== {qid}: {json.dumps(pattern, ensure_ascii=False)} -- "
                  f"bad pattern: {exc}")
            bad = True
            continue
        context = int(q.get("context", args.context))
        max_per_file = int(q.get("max_per_file", args.max_per_file))

        lines, hit_files, searched, more = [], 0, 0, False
        for name in files:
            pages = pages_cached(str(name))
            if pages is None:
                continue
            searched += 1
            hits, cut = search(pages, matcher, context, max_per_file, args.raw)
            more = more or cut
            if hits:
                hit_files += 1
            for page, text in hits:
                lines.append((Path(name).name, str(name), page, text))

        shown, used = [], 0
        for record in lines:
            line = f"{record[0]}:{record[2]}: {record[3]}"
            if shown and used + len(line) > args.max_chars:
                break
            shown.append(line)
            used += len(line)
        label = json.dumps(pattern, ensure_ascii=False)
        if lines:
            any_hit = True
            print(f"== {qid}: {label} -- {len(lines)} hit"
                  f"{'s' if len(lines) != 1 else ''} in {hit_files} of "
                  f"{searched} files")
            for line in shown:
                print(line)
            if len(shown) < len(lines):
                print(f"   ... {len(lines) - len(shown)} more hits not shown "
                      f"(narrow the pattern or name fewer files)")
            if more:
                print(f"   ... stopped at {max_per_file} hits in at least one "
                      f"file (raise max_per_file to see the rest)")
        else:
            print(f"== {qid}: {label} -- no hits in {searched} files")
        records.append({"id": qid, "pattern": pattern, "files_searched": searched,
                        "hits": [{"file": f, "path": path, "page": pg, "text": t}
                                 for f, path, pg, t in lines]})

    if args.json:
        print(json.dumps({"queries": records, "unreadable": unreadable},
                         indent=1))
    for path in unreadable:
        print(f"pdf_page_grep: could not extract text: {path}", file=sys.stderr)
        print(f"== UNREADABLE: {path} -- not searched; \"no hits\" above does "
              f"not cover it")
    if unreadable or bad:
        return 2
    return 0 if any_hit else 1


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Find a string in PDFs and report page numbers.")
    ap.add_argument("pattern", nargs="?")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--batch", metavar="FILE",
                    help="JSON array of queries (or - for stdin): run them "
                         "all in one call; positional arguments are then the "
                         "default files")
    ap.add_argument("--max-chars", type=int, default=3000,
                    help="batch mode: cap on the hit text printed per query "
                         "(default 3000)")
    ap.add_argument("-e", "--regex", action="store_true",
                    help="treat PATTERN as a regular expression")
    ap.add_argument("-w", "--word", action="store_true",
                    help="match whole words only")
    ap.add_argument("-s", "--case-sensitive", action="store_true")
    ap.add_argument("-c", "--context", type=int, default=40,
                    help="characters of context around each hit (default 40)")
    ap.add_argument("--max-per-file", type=int, default=20,
                    help="stop after this many hits in one file (default 20)")
    ap.add_argument("--raw", action="store_true",
                    help="search the page as extracted, preserving line breaks "
                         "and layout padding; by default whitespace is collapsed "
                         "so phrases spanning a line break still match")
    ap.add_argument("--json", action="store_true",
                    help="emit JSON records instead of grep-style lines")
    args = ap.parse_args()

    if args.batch:
        defaults = ([args.pattern] if args.pattern else []) + args.files
        return run_batch(args, defaults)
    if not args.pattern or not args.files:
        ap.error("PATTERN and at least one FILE are required (or use --batch)")

    matcher = build_matcher(args.pattern, args.regex, args.word,
                            args.case_sensitive)
    results, unreadable = [], []

    files = expand_files(args.files)
    if not files:
        print("pdf_page_grep: no PDFs in the directory given", file=sys.stderr)
        return 2
    for name in files:
        path = Path(name)
        pages = pages_of(path)
        if pages is None:
            unreadable.append(str(path))
            continue
        hits = 0
        for number, raw_page in enumerate(pages, 1):
            page_text = raw_page if args.raw else normalize(raw_page)
            for match in matcher.finditer(page_text):
                results.append({
                    "file": path.name,
                    "path": str(path),
                    "page": number,
                    "text": snippet(page_text, match, args.context),
                })
                hits += 1
                if hits >= args.max_per_file:
                    break
            if hits >= args.max_per_file:
                break

    if args.json:
        print(json.dumps({"hits": results, "unreadable": unreadable}, indent=1))
    else:
        for r in results:
            print(f"{r['file']}:{r['page']}: {r['text']}")
        for path in unreadable:
            print(f"pdf_page_grep: could not extract text: {path}",
                  file=sys.stderr)

    if unreadable:
        return 2
    return 0 if results else 1


if __name__ == "__main__":
    sys.exit(main())
