#!/usr/bin/env python3
"""Assemble what the delegated passes wrote, so nothing is typed twice.

A delegated pass writes its full results once, to a file, and hands the
caller only its counts and its problem rows.  This script does the copying
that the caller used to do by retyping:

    pass_results.py facts <facts-*.json ...> --out <TMPDIR>/facts.json \\
        --table <TMPDIR>/results/pass4.md
        Merge the Pass 4 facts ledgers (one per fact-check agent), write the
        single ledger cite_review.py reads, and render the Fact Check table
        and its summary line from it.

    pass_results.py via <TMPDIR>/results/pass3b.md --out <TMPDIR>/via.json
        Derive the citation -> verification-tier map cite_review.py takes as
        --via-json from the Pass 3B results table.

    pass_results.py render <stem>-ANALYSIS.md --results-dir <TMPDIR>/results
        Replace each placeholder line in the analysis document

            <!-- include: pass3b -->

        with the contents of <results-dir>/pass3b.md.

Nothing here is silent.  A placeholder whose results file is missing is
replaced by a visible line saying so, and the script exits 1: a report that
dropped a section must not look like a report that had nothing to say.

Stdlib only; runs on any python3.

Exit status: 0 done; 1 something was missing or unreadable (stdout says
what); 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# facts: merge ledgers, render the Fact Check table
# ---------------------------------------------------------------------------

_RESULT_ORDER = ("Verified", "Discrepancy", "Unverified")


def _claims(path: Path) -> list:
    raw = json.loads(path.read_text(encoding="utf-8"))
    claims = raw.get("claims") if isinstance(raw, dict) else raw
    if not isinstance(claims, list):
        raise ValueError("not a JSON array of claims")
    return [c for c in claims if isinstance(c, dict) and c.get("claim")]


def _first_number(para) -> float:
    m = re.search(r"\d+", str(para or ""))
    return float(m.group()) if m else float("inf")


def _result_class(result) -> str:
    """Verified / Discrepancy / Unverified, from whatever the pass wrote."""
    text = str(result or "").strip().lower()
    if text.startswith("verif"):
        return "Verified"
    if text.startswith("discrep") or text.startswith("contradict"):
        return "Discrepancy"
    return "Unverified"


def _cell(text) -> str:
    """One markdown table cell: no line breaks, no bare pipes."""
    text = " ".join(str(text if text is not None else "").split())
    return re.sub(r"(?<!\\)\|", r"\\|", text)


def _source_label(source: dict) -> str:
    raw = str(source.get("raw") or "").strip()
    if raw:
        return raw
    label = str(source.get("item") or source.get("file") or "").strip()
    if source.get("page"):
        label += f", p. {source['page']}"
    elif source.get("para_pin"):
        label += f", {source['para_pin']}"
    return label


def _evidence_labels(evidence) -> list:
    """Source labels for a composite claim, whose sources live in the cells
    of its evidence table: "evidence table, 6 rows" and each document once."""
    if not isinstance(evidence, dict):
        return []
    rows = [r for r in evidence.get("rows") or [] if isinstance(r, dict)]
    if not rows:
        return []
    items = []
    cells = [cell for r in rows for cell in (r.get("cells") or {}).values()]
    cells.append(evidence.get("completeness"))
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        item = str(cell.get("item") or cell.get("file") or "").strip()
        if item and item not in items:
            items.append(item)
    head = f"evidence table, {len(rows)} row{'s' if len(rows) != 1 else ''}"
    return [head + (": " + ", ".join(items) if items else "")]


def facts_table(claims: list) -> str:
    lines = ["| ¶ | Claim | Source Document(s) | Result | Notes |",
             "|---|-------|-------------------|--------|-------|"]
    counts = dict.fromkeys(_RESULT_ORDER, 0)
    for c in claims:
        sources = [s for s in c.get("sources") or [] if isinstance(s, dict)]
        labels = [lab for lab in map(_source_label, sources) if lab]
        if not labels:
            labels = _evidence_labels(c.get("evidence"))
        counts[_result_class(c.get("result"))] += 1
        lines.append("| " + " | ".join((
            _cell(c.get("para")), _cell(c.get("claim")),
            _cell("; ".join(labels) or "—"),
            _cell(c.get("result") or "Unverified"),
            _cell(c.get("note")))) + " |")
    lines.append("")
    lines.append(
        f"**Summary:** {len(claims)} facts checked. "
        f"{counts['Verified']} verified. "
        f"{counts['Discrepancy']} discrepancies. "
        f"{counts['Unverified']} unverified.")
    return "\n".join(lines) + "\n"


def cmd_facts(args) -> int:
    merged, status = [], 0
    for name in args.ledgers:
        path = Path(name)
        try:
            claims = _claims(path)
        except (OSError, ValueError) as exc:
            print(f"facts: cannot read {path}: {exc}")
            status = 1
            continue
        print(f"facts: {path.name}: {len(claims)} claims")
        merged.extend(claims)
    # Stable sort: claims keep their ledger order within a paragraph.
    merged.sort(key=lambda c: _first_number(c.get("para")))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(merged, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
    if args.table:
        table = Path(args.table)
        table.parent.mkdir(parents=True, exist_ok=True)
        table.write_text(facts_table(merged), encoding="utf-8")
    counts = dict.fromkeys(_RESULT_ORDER, 0)
    for c in merged:
        counts[_result_class(c.get("result"))] += 1
    print(f"facts: {len(merged)} claims merged -- "
          + ", ".join(f"{counts[k]} {k.lower()}" for k in _RESULT_ORDER))
    if status:
        print("facts: INCOMPLETE -- a ledger above could not be read; its "
              "claims are missing from the table")
    return status


# ---------------------------------------------------------------------------
# via: citation -> tier map from the Pass 3B table
# ---------------------------------------------------------------------------

_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")


def _split_row(line: str) -> list:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|")
            for c in re.split(r"(?<!\\)\|", line)]


def _plain(cell: str) -> str:
    """Cell text without markdown links, emphasis or code marks."""
    cell = _LINK_RE.sub(r"\1", cell)
    return " ".join(re.sub(r"[*_`]", "", cell).split())


def tables(text: str):
    """Yield (header cells, [row cells, ...]) for each markdown table."""
    lines = text.splitlines()
    i = 0
    while i < len(lines) - 1:
        if (lines[i].lstrip().startswith("|")
                and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1])):
            header = _split_row(lines[i])
            rows = []
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_split_row(lines[i]))
                i += 1
            yield header, rows
        else:
            i += 1


def via_map(text: str) -> tuple:
    """({citation: tier}, rows_seen) from the first table with a Via column."""
    for header, rows in tables(text):
        names = [_plain(h).casefold() for h in header]
        if "via" not in names or "citation" not in names:
            continue
        via_i, cite_i = names.index("via"), names.index("citation")
        link_i = names.index("source link") if "source link" in names else None
        out = {}
        for row in rows:
            if len(row) <= max(via_i, cite_i):
                continue
            tier = _plain(row[via_i])
            if not tier or tier.casefold() in ("not found", "n/a", "—", "-"):
                continue
            keys = [_plain(row[cite_i])]
            if link_i is not None and len(row) > link_i:
                # The link text is the normalized cite cite_review.py keys on.
                keys.extend(m.group(1).strip()
                            for m in _LINK_RE.finditer(row[link_i]))
            for key in keys:
                if key:
                    out.setdefault(key, tier)
        return out, len(rows)
    return {}, 0


def cmd_via(args) -> int:
    path = Path(args.results)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"via: cannot read {path}: {exc}")
        return 1
    mapping, rows = via_map(text)
    if not rows:
        print(f"via: no table with Citation and Via columns in {path.name}; "
              f"nothing written -- omit --via-json")
        return 1
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(mapping, ensure_ascii=False, indent=1) + "\n",
                   encoding="utf-8")
    print(f"via: {rows} table rows -> {len(mapping)} keys in {out}")
    return 0


# ---------------------------------------------------------------------------
# render: splice results files into the analysis document
# ---------------------------------------------------------------------------

_INCLUDE_RE = re.compile(r"^[ \t]*<!--\s*include:\s*([A-Za-z0-9_.-]+)\s*-->[ \t]*$",
                         re.M)


_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*)$")


def _fit_section(body: str) -> str:
    """A results file, shaped to sit under the section heading that includes it.

    The analysis document already has the "## Fact Check" (etc.) heading.  A
    results file that opens with a title of its own would put two headings in
    a row, and any "##" inside it would start a new top-level section, so the
    opening title is dropped and other headings become "###" or deeper.
    Lines inside a code fence are left alone.
    """
    lines = body.split("\n")
    out, fenced, seen_text = [], False, False
    for line in lines:
        if line.lstrip().startswith("```"):
            fenced = not fenced
        m = None if fenced else _HEADING_RE.match(line)
        if m and not seen_text:
            seen_text = True          # the file's own title: drop it
            continue
        if m and len(m.group(1)) < 3:
            line = "### " + m.group(2)
        if line.strip():
            seen_text = True
        out.append(line)
    return "\n".join(out).strip("\n")


def render(text: str, results_dir: Path) -> tuple:
    """Return (new text, [names included], [names missing])."""
    included, missing = [], []

    def sub(match):
        name = match.group(1)
        stem = name[:-3] if name.endswith(".md") else name
        path = results_dir / f"{stem}.md"
        try:
            body = path.read_text(encoding="utf-8").strip("\n")
        except OSError:
            body = ""
        if not body.strip():
            missing.append(stem)
            return (f"**[jetredline: the results file `{stem}.md` is missing "
                    f"or empty, so this section was not assembled. The pass "
                    f"may have run; its results are not in this report.]**")
        included.append(stem)
        return _fit_section(body)

    return _INCLUDE_RE.sub(sub, text), included, missing


def cmd_render(args) -> int:
    path = Path(args.analysis)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"render: cannot read {path}: {exc}")
        return 1
    new, included, missing = render(text, Path(args.results_dir))
    if new != text:
        path.write_text(new, encoding="utf-8")
    for name in included:
        print(f"render: included {name}.md")
    for name in missing:
        print(f"render: MISSING {name}.md -- a visible notice was written in "
              f"its place")
    if not included and not missing:
        print("render: no placeholders found (already rendered, or none "
              "written)")
    return 1 if missing else 0


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Assemble delegated-pass results files.")
    sub = ap.add_subparsers(dest="command", required=True)

    f = sub.add_parser("facts", help="merge facts ledgers; render the table")
    f.add_argument("ledgers", nargs="+")
    f.add_argument("--out", help="merged ledger (cite_review.py --facts-json)")
    f.add_argument("--table", help="markdown Fact Check table to write")
    f.set_defaults(func=cmd_facts)

    v = sub.add_parser("via", help="via.json from the Pass 3B table")
    v.add_argument("results")
    v.add_argument("--out", required=True)
    v.set_defaults(func=cmd_via)

    r = sub.add_parser("render", help="splice results into the analysis")
    r.add_argument("analysis")
    r.add_argument("--results-dir", required=True)
    r.set_defaults(func=cmd_render)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
