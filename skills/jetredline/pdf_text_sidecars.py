#!/usr/bin/env python3
"""Write a `<file>.txt` text sidecar beside each PDF, once.

Pass 4 (fact check) and Pass 6 (brief matching) both read the briefs, and
Pass 4 reads every record item. Each used to run `pdftotext` for itself, so
the same files were extracted two or three times a run and the two passes
were not guaranteed to be reading identical text. Step 0 now runs this once;
`pdf_page_grep.py` and the passes then use the sidecars.

For each PDF:
    - `<stem>.ocr.pdf` beside it, if present, is the text source (the OCR
      recovery ladder persists its output under that name), and the sidecar
      is still named for the original: `<stem>.txt`.
    - A sidecar at least as new as its source is kept, not rewritten.
    - Text comes from `pdftotext` if poppler is installed, else pypdf. Pages
      are separated by form feeds either way, so page numbers line up with
      `pdf_page_grep.py`.
    - Pages that poppler's layout analysis shatters into one flow per word
      (scanned transcripts with an OCR layer) are taken from
      `pdftotext -raw` instead, in stored order (reading_order.py). Without
      this, a quotation search against a transcript page fails even though
      every word is in the sidecar. Sidecars written before this handling
      existed are rewritten once (READING_ORDER_SINCE).

Concealed text. Each PDF is also scanned for text a reader of the page
cannot see (hidden_text.py; needs PyMuPDF), and concealed passages are removed
from the sidecar, so the passes read the document a person reads. pypdf and
pdftotext both return invisible text exactly as they return visible text, so
without this a white-on-white payload in a brief reaches the model verbatim.
Everything removed is disclosed: the count is printed, and with --hidden-dir
the findings are merged into that directory's summary and report (see
hidden_scan.py). A sidecar that was kept is still checked, and rewritten if
it holds a concealed passage. A PDF that could not be scanned says so; its
sidecar is written unredacted and the file is reported as not scanned.

Usage:
    pdf_text_sidecars.py FILE_OR_DIR [FILE_OR_DIR ...] [--force] [--json]
                         [--hidden-dir <TMPDIR>/hidden] [--no-hidden-scan]

A directory means every `*.pdf` directly inside it. `*.ocr.pdf` files are
never treated as documents in their own right.

Output, one line per PDF:
    written  R12 - Order.pdf  (3 pages, 4,812 chars)
    kept     R13 - Notice.pdf
    redacted R14 - Brief.pdf  (2 concealed passages removed)
    empty    R37 - Tax Statement.pdf  (1 page, 0 chars)  <- needs the OCR ladder
    failed   R40 - Exhibit.pdf: <reason>

Exit status: 0 when every PDF has a sidecar (written, kept, or empty), 2 on
a usage error or if any file failed. `empty` is not a failure here: the file
has no text layer, which is `textquality.py`'s finding to act on.
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

try:  # concealed-text scan; extraction still works without it
    import hidden_scan
    import hidden_text
except ImportError:  # pragma: no cover - a partial install
    hidden_scan = None
    hidden_text = None

try:  # per-page reading order; plain pdftotext without it
    import reading_order
except ImportError:  # pragma: no cover - a partial install
    reading_order = None

#: Sidecars older than this (2026-12-14 UTC) predate reading-order handling
#: and may hold transcript pages in shattered order; they are rewritten once.
READING_ORDER_SINCE = 1797206400


def _pdftotext(pdf: Path):
    """(text, pages read in stored order) from pdftotext, or None."""
    if not shutil.which("pdftotext"):
        return None
    if reading_order is not None:
        got = reading_order.read_pages(pdf)
        if got is None:
            return None
        pages, reordered = got
        return "".join(p + "\f" for p in pages), reordered
    try:
        r = subprocess.run(["pdftotext", str(pdf), "-"],
                           capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.decode("utf-8", errors="replace"), []


def _pypdf(pdf: Path):
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(pdf))
        # pypdf reads in stored order already.
        return "\f".join((p.extract_text() or "") for p in reader.pages), []
    except Exception:
        return None


def extract_text(pdf: Path):
    """(text, method, reordered) for a PDF, or (None, None, []).

    ``reordered`` lists the 1-indexed pages read in stored order because
    poppler's layout analysis shattered them.
    """
    for method, fn in (("pdftotext", _pdftotext), ("pypdf", _pypdf)):
        got = fn(pdf)
        if got is not None:
            text, reordered = got
            return text, method, reordered
    return None, None, []


def is_ocr_copy(pdf: Path) -> bool:
    return pdf.name.lower().endswith(".ocr.pdf")


def collect(paths) -> tuple[list[Path], list[str]]:
    """PDFs named by the arguments, in order, without duplicates."""
    pdfs: list[Path] = []
    problems: list[str] = []
    seen = set()
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            found = sorted(q for q in p.glob("*.pdf") if q.is_file())
        elif p.is_file() and p.suffix.lower() == ".pdf":
            found = [p]
        else:
            problems.append(f"{raw}: not a PDF or a directory")
            continue
        for q in found:
            if is_ocr_copy(q) or q.resolve() in seen:
                continue
            seen.add(q.resolve())
            pdfs.append(q)
    return pdfs, problems


def _scan(pdf: Path, source: Path):
    """(record, review) from the concealed-text scan of ``source``, or
    (None, None) when the scanner is not installed."""
    if hidden_scan is None:
        return None, None
    record, review = hidden_scan.scan_pdf(source)
    record["file"] = str(pdf)
    if source != pdf:
        record["scanned_source"] = str(source)
    return record, review


_WITHHELD_MARK = "[jetredline: "


def _redact(text: str, review) -> tuple[str, int]:
    """``text`` without the passages a reader of the page cannot see.

    When anything is removed, a one-line note is put at the top of the text
    naming the pages. A pass that greps this file and finds nothing must be
    able to tell that the file is not the whole text layer: some of what was
    removed is OCR text over a faint stretch of a scan, which is on the page
    for anyone who looks at it.
    """
    if review is None or not review.scanned:
        return text, 0
    cleaned, removed = hidden_text.redact_concealed(text, review)
    if removed and not cleaned.startswith(_WITHHELD_MARK):
        pages = ", ".join(str(p) for p in review.pages_affected if p)
        cleaned = (
            f"{_WITHHELD_MARK}{removed} passage(s) not visible on the page "
            f"were withheld from this text"
            + (f" (page(s) {pages})" if pages else "")
            + ". Before concluding this document is silent on a point, look "
              "at those pages as images (pdftoppm -png, then Read the PNG; "
              "never Read the PDF itself).]\n" + cleaned)
    return cleaned, removed


def write_sidecar(pdf: Path, force: bool = False, scan: bool = True) -> dict:
    """Ensure `<stem>.txt` exists beside ``pdf``. Returns a result dict.

    With ``scan``, the result carries the concealed-text record under
    ``hidden`` (concealed text included: callers must not print it) and the
    number of passages removed from the sidecar under ``concealed_removed``.
    """
    sidecar = pdf.with_suffix(".txt")
    ocr = pdf.with_name(pdf.stem + ".ocr.pdf")
    source = ocr if ocr.is_file() else pdf
    result = {"pdf": str(pdf), "sidecar": str(sidecar),
              "source": str(source)}
    record, review = _scan(pdf, source) if scan else (None, None)
    if record is not None:
        result["hidden"] = record
        record["redacted_from_text"] = 0
    try:
        if (not force and sidecar.is_file()
                and sidecar.stat().st_mtime >= source.stat().st_mtime
                and sidecar.stat().st_mtime >= READING_ORDER_SINCE):
            # Current, but possibly written before the scan existed, or by
            # another tool: make sure it does not carry a concealed passage.
            removed = 0
            if review is not None and review.scanned and review.spans:
                old = sidecar.read_text(encoding="utf-8", errors="replace")
                cleaned, removed = _redact(old, review)
                if removed:
                    sidecar.write_text(cleaned, encoding="utf-8")
                    record["redacted_from_text"] = removed
                else:
                    record["sidecar_already_redacted"] = True
            result["status"] = "redacted" if removed else "kept"
            result["concealed_removed"] = removed
            return result
    except OSError as e:
        result.update(status="failed", reason=str(e))
        return result

    got = extract_text(source)
    text, method = got[0], got[1]
    reordered = list(got[2]) if len(got) > 2 else []
    if text is None:
        result.update(status="failed",
                      reason="neither pdftotext nor pypdf could read it")
        return result
    text, removed = _redact(text, review)
    result["concealed_removed"] = removed
    if record is not None:
        record["redacted_from_text"] = removed
    try:
        sidecar.write_text(text, encoding="utf-8")
    except OSError as e:
        result.update(status="failed", reason=f"cannot write sidecar: {e}")
        return result
    chars = len("".join(text.split()))
    result.update(status="written" if chars else "empty", method=method,
                  pages=text.count("\f") + (0 if text.endswith("\f") else 1),
                  chars=chars, reordered=reordered)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Write <file>.txt text sidecars beside PDFs, once")
    parser.add_argument("paths", nargs="+", help="PDF files or directories")
    parser.add_argument("--force", action="store_true",
                        help="rewrite sidecars that are already current")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--hidden-dir",
                        help="merge concealed-text findings into this "
                             "directory's summary and report (hidden_scan.py)")
    parser.add_argument("--no-hidden-scan", action="store_true",
                        help="skip the concealed-text scan and redaction")
    args = parser.parse_args()

    pdfs, problems = collect(args.paths)
    results = [write_sidecar(p, force=args.force,
                             scan=not args.no_hidden_scan) for p in pdfs]

    # The scan records hold the concealed text itself. Take them out of the
    # results before anything is printed; they go only to --hidden-dir.
    records = []
    for r in results:
        rec = r.pop("hidden", None)
        if rec is not None:
            records.append(rec)
            r["concealed_findings"] = len(rec.get("findings", []))
            # What to call the removed text: concealed, or OCR text over a
            # faint or blank stretch of a scan (withheld, not concealment).
            hid, _scan = hidden_scan.count_kinds(rec.get("findings"))
            r["removed_kind"] = ("concealed" if hid
                                 else "unseen scan-text")
            r["hidden_scanned"] = bool(rec.get("scanned"))
    hidden_summary = None
    if args.hidden_dir and records:
        hidden_summary = hidden_scan.record_results(args.hidden_dir, records)

    if args.json:
        payload = {"results": results, "problems": problems}
        if hidden_summary is not None:
            payload["hidden_text"] = {
                k: hidden_summary[k] for k in (
                    "files_examined", "files_not_scanned",
                    "files_with_findings", "findings_total")}
        print(json.dumps(payload, indent=2))
    else:
        for r in results:
            name = Path(r["pdf"]).name
            if r["status"] == "failed":
                print(f"failed   {name}: {r['reason']}")
            elif r["status"] == "kept":
                print(f"kept     {name}")
            elif r["status"] == "redacted":
                print(f"redacted {name}  ({r['concealed_removed']} "
                      f"{r.get('removed_kind', 'concealed')} passage(s) "
                      f"removed)")
            else:
                pages = r["pages"]
                detail = (f"({pages} page{'s' if pages != 1 else ''}, "
                          f"{r['chars']:,} chars)")
                tail = "  <- needs the OCR ladder" if r["status"] == "empty" else ""
                if r.get("reordered"):
                    rng = (reading_order.page_ranges(r["reordered"])
                           if reading_order else
                           ", ".join(map(str, r["reordered"])))
                    tail += f"  (stored order on page(s) {rng})"
                if r.get("concealed_removed"):
                    tail += (f"  <- {r['concealed_removed']} "
                             f"{r.get('removed_kind', 'concealed')} "
                             f"passage(s) removed")
                print(f"{r['status']:<8} {name}  {detail}{tail}")
        for msg in problems:
            print(f"error: {msg}", file=sys.stderr)
        counts = {s: sum(1 for r in results if r["status"] == s)
                  for s in ("written", "kept", "redacted", "empty", "failed")}
        print(f"{len(results)} PDF(s): {counts['written']} written, "
              f"{counts['kept']} kept, {counts['redacted']} redacted, "
              f"{counts['empty']} empty, {counts['failed']} failed",
              file=sys.stderr)
        if args.no_hidden_scan:
            print("Concealed-text scan skipped (--no-hidden-scan).",
                  file=sys.stderr)
        elif not records:
            print("Concealed-text scan unavailable (hidden_scan.py could not "
                  "be loaded): these PDFs were NOT scanned and the sidecars "
                  "are unredacted.", file=sys.stderr)
        else:
            found = sum(len(rec.get("findings", [])) for rec in records)
            unscanned = sum(1 for rec in records if not rec.get("scanned"))
            print(f"Concealed text: {found} passage(s) found in "
                  f"{sum(1 for rec in records if rec.get('findings'))} "
                  f"file(s); {unscanned} file(s) not scanned.",
                  file=sys.stderr)
            if unscanned:
                reason = next((rec.get("unavailable_reason") for rec in records
                               if not rec.get("scanned")), "")
                print(f"  NOT SCANNED is not clean. First reason: {reason}",
                      file=sys.stderr)
            if found and args.hidden_dir:
                print(f"  Summary (safe to read): "
                      f"{Path(args.hidden_dir) / hidden_scan.SUMMARY_NAME}",
                      file=sys.stderr)
            elif found:
                print("  Re-run with --hidden-dir to record the findings.",
                      file=sys.stderr)

    failed = any(r["status"] == "failed" for r in results)
    return 2 if (failed or problems) else 0


if __name__ == "__main__":
    sys.exit(main())
