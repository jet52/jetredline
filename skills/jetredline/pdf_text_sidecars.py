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

Usage:
    pdf_text_sidecars.py FILE_OR_DIR [FILE_OR_DIR ...] [--force] [--json]

A directory means every `*.pdf` directly inside it. `*.ocr.pdf` files are
never treated as documents in their own right.

Output, one line per PDF:
    written  R12 - Order.pdf  (3 pages, 4,812 chars)
    kept     R13 - Notice.pdf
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


def _pdftotext(pdf: Path):
    if not shutil.which("pdftotext"):
        return None
    try:
        r = subprocess.run(["pdftotext", str(pdf), "-"],
                           capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.decode("utf-8", errors="replace")


def _pypdf(pdf: Path):
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(str(pdf))
        return "\f".join((p.extract_text() or "") for p in reader.pages)
    except Exception:
        return None


def extract_text(pdf: Path):
    """(text, method) for a PDF, or (None, None) if nothing could read it."""
    for method, fn in (("pdftotext", _pdftotext), ("pypdf", _pypdf)):
        text = fn(pdf)
        if text is not None:
            return text, method
    return None, None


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


def write_sidecar(pdf: Path, force: bool = False) -> dict:
    """Ensure `<stem>.txt` exists beside ``pdf``. Returns a result dict."""
    sidecar = pdf.with_suffix(".txt")
    ocr = pdf.with_name(pdf.stem + ".ocr.pdf")
    source = ocr if ocr.is_file() else pdf
    result = {"pdf": str(pdf), "sidecar": str(sidecar),
              "source": str(source)}
    try:
        if (not force and sidecar.is_file()
                and sidecar.stat().st_mtime >= source.stat().st_mtime):
            result["status"] = "kept"
            return result
    except OSError as e:
        result.update(status="failed", reason=str(e))
        return result

    text, method = extract_text(source)
    if text is None:
        result.update(status="failed",
                      reason="neither pdftotext nor pypdf could read it")
        return result
    try:
        sidecar.write_text(text, encoding="utf-8")
    except OSError as e:
        result.update(status="failed", reason=f"cannot write sidecar: {e}")
        return result
    chars = len("".join(text.split()))
    result.update(status="written" if chars else "empty", method=method,
                  pages=text.count("\f") + (0 if text.endswith("\f") else 1),
                  chars=chars)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Write <file>.txt text sidecars beside PDFs, once")
    parser.add_argument("paths", nargs="+", help="PDF files or directories")
    parser.add_argument("--force", action="store_true",
                        help="rewrite sidecars that are already current")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    pdfs, problems = collect(args.paths)
    results = [write_sidecar(p, force=args.force) for p in pdfs]

    if args.json:
        print(json.dumps({"results": results, "problems": problems}, indent=2))
    else:
        for r in results:
            name = Path(r["pdf"]).name
            if r["status"] == "failed":
                print(f"failed   {name}: {r['reason']}")
            elif r["status"] == "kept":
                print(f"kept     {name}")
            else:
                pages = r["pages"]
                detail = (f"({pages} page{'s' if pages != 1 else ''}, "
                          f"{r['chars']:,} chars)")
                tail = "  <- needs the OCR ladder" if r["status"] == "empty" else ""
                print(f"{r['status']:<8} {name}  {detail}{tail}")
        for msg in problems:
            print(f"error: {msg}", file=sys.stderr)
        counts = {s: sum(1 for r in results if r["status"] == s)
                  for s in ("written", "kept", "empty", "failed")}
        print(f"{len(results)} PDF(s): {counts['written']} written, "
              f"{counts['kept']} kept, {counts['empty']} empty, "
              f"{counts['failed']} failed", file=sys.stderr)

    failed = any(r["status"] == "failed" for r in results)
    return 2 if (failed or problems) else 0


if __name__ == "__main__":
    sys.exit(main())
