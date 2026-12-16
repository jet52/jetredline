# Step 9: Batch Edit Workflow (`apply_edits.py`)

SKILL.md Step 9 carries the command, the JSON shape, and the rules that matter on every run. This file holds the rest: the full schema, hyperlink edits, the nonbreaking-space dispositions with the counting command, what the script does internally, and the plain-text-input path. `$SKILL_DIR` and `$VENV_PYTHON` are the literal paths captured in SKILL.md's Environment Setup.

**If the opinion is a .docx file:** its text was already extracted in step 3 via `extract_text.py`; apply edits directly to the **original** .docx with `apply_edits.py` (no unpack/pack, no docx plugin).

**Single-session editing.** All tracked changes and comments must be applied in a single `apply_edits.py` execution against the original .docx. Do not run apply_edits.py → edit its output → run it again on that output. Multiple cycles cause ID collisions and orphaned artifacts. If retrying, start fresh from the original .docx.

**If the opinion is plain text or another format:** create a new .docx using the docx skill (discovery and reading rules in `references/environment-setup.md`), with tracked-change markup showing all edits.

## 9a. Collect all edits into a JSON file

Gather your own edits — Pass 2 (style/grammar, when not delegated), Pass 3A (citation format), Pass 5 (analytical rigor), Step 8a caption and parallel-cite corrections, and Step 8b treatment comments — into a single JSON array. A delegated Pass 2 writes its entries to `<TMPDIR>/edits-pass2.json` itself, in this same format; do not copy them (9b applies both files in one run).
```json
[
    {
        "type": "replace",
        "para": 3,
        "old": "It is well settled that the court",
        "new": "The court",
        "comment": "Cut throat-clearing (Redbook § 11.3)"
    },
    {
        "type": "replace",
        "para": 7,
        "old": "and/or",
        "new": "or"
    },
    {
        "type": "comment",
        "para": 12,
        "anchor": "we find that",
        "comment": "Consider replacing 'we find' — implies independent factfinding under clear-error review"
    }
]
```
Write this JSON to `<TMPDIR>/edits.json`.

**`para` is the paragraph number a reader sees.** It is the N of `[¶N]` at the start of the paragraph in the markdown `extract_text.py` produced (a literal ¶ marker, or Word's automatic numbering). It is not a count of Word paragraphs from the top of the file.

- ¶ N covers the numbered paragraph and everything up to the next numbered one: a block quote or a heading that follows ¶ 12 is `"para": 12`.
- Omit `para` for text with no ¶ of its own (the caption, counsel lines, anything before ¶ 1) and for a draft with no paragraph numbers. The whole document is then searched.
- `para` says where to look first; it is never a licence to guess. Text that is not in the paragraph named but occurs in exactly one other is edited there, and the result reports it (`message`, and `para_found` with the ¶ it landed in). Text that occurs in several paragraphs, none of them the one named, makes the edit **fail**: correct `para` or lengthen the span.
- A draft with no paragraph numbers keeps the old meaning as a fallback: `para` is tried as the 1-indexed Word paragraph.

**Extraction markers.** `extract_text.py` marks headings (`# I`, `## A`) and block-quote lines (`> `) in the markdown. They are not in the .docx: keep them out of `old`, `new`, and `anchor`. `apply_edits.py` strips a leading marker copied by mistake when the text as written matches no paragraph, but a marker in the middle of a span still fails.

**Span width.** `old` and `new` are applied literally: the tracked deletion covers exactly `old` and the insertion covers exactly `new`. Use the **shortest span that is unique within its paragraph** — a phrase or clause, not the surrounding sentence — so the strikethrough covers only what actually changed. If `old` turns out to repeat within its paragraph, the first occurrence is edited and the result carries `"matches": N`; lengthen the span and re-run if that picked the wrong one.

**Comments are optional.** Attach `comment` only when a reader might question the change. Omit it when the diff is self-evident (`and/or` → `or`, an added Oxford comma, a cut throat-clearer). Repeated boilerplate comments on mechanical edits make the redline slower to review, not faster.

## 9b. Run `apply_edits.py`

Directly on the original .docx (no unpack step):
```bash
$VENV_PYTHON "$SKILL_DIR/apply_edits.py" --input <input.docx> --edits <TMPDIR>/edits.json --author "Claude" --output <output.docx>
```

`--edits` takes one or more files and applies them in the order given, as one run. With a delegated Pass 2, write `--edits <TMPDIR>/edits-pass2.json <TMPDIR>/edits.json`. This is still a single execution against the original, so the single-session rule above holds. Each result then carries `source` (the file) and `source_index` (the edit's position in that file) beside the run-wide `edit_index`. Two edits over the same words cannot both apply: the later one fails. Fold them into one edit, remove the other entry from its file, and re-run from the original.

**Nonbreaking spaces.** The space after `¶`/`§` should be a nonbreaking space (U+00A0), but this is **never** proposed as a tracked change — a change bar on every citation drowns out the substantive edits. Two dispositions, in order of preference:

1. **Default — report it.** Count the offending spaces in the extracted markdown and note them in the analysis document (see `references/analysis-template.md`, Summary of Edits). The user fixes them in Word with one find/replace.
2. **On request only — normalize deterministically.** If the user asks for the nonbreaking spaces to be applied, add `--normalize-nbsp` to the 9b command. It rewrites the space after each `¶`/`§` **without tracked changes** (no change bars), leaves struck text alone, and is idempotent. It skips record cites (below) and counts them as `nbsp_skipped_record_cites`. Report the `nbsp_normalized` count from the summary in your Step 12 message — an untracked change must always be disclosed. Never pass this flag unprompted.

**Record cites are the exception.** N.D.R.App.P. 30(b)(1) writes a record cite with **no** space after the `¶`: `(R156:12:¶3)`. A drafter's `R45:12:¶ 15` needs the space deleted, not made nonbreaking, so neither disposition touches it: both count it separately as `record_cites`, and the analysis document reports it on its own line. Deleting it changes what the page looks like, so it is never applied untracked.

To count for disposition 1 (one shared detector with `--normalize-nbsp`, so the two cannot disagree):
```bash
$VENV_PYTHON "$SKILL_DIR/apply_edits.py" --count-nbsp <TMPDIR>/<draft>.md
```
It prints `{"case_law": N, "record_cites": M}`: `case_law` feeds the nonbreaking-space line, `record_cites` the record-citation line.

The script operates directly on the .docx ZIP archive — no unpack/pack pipeline, no dependency on the docx plugin. It:
- Reads document.xml from the original ZIP
- Applies all tracked changes and comments via DOM manipulation
- Serializes XML as UTF-8 with `standalone="yes"`
- Builds the output ZIP preserving original entry metadata
- Produces files Word opens cleanly (no encoding or ZIP metadata issues)

## 9c. Check the output

Parse the JSON summary `apply_edits.py` prints on stdout. Its keys:

| Key | Meaning |
| --- | --- |
| `status` | `"ok"`, or `"error"` if any edit failed (the script then exits 1) |
| `edits_total` | number of edits in the file |
| `edits_applied` / `edits_partial` / `edits_skipped` / `edits_failed` | counts by outcome |
| `nbsp_normalized` | spaces rewritten by `--normalize-nbsp` (0 without the flag) |
| `nbsp_skipped_record_cites` | record-cite spaces `--normalize-nbsp` left alone (0 without the flag); report them on the record-citation line |
| `edit_results` | one object per edit, in input order |

Each `edit_results[]` object has `edit_index` (0-based position in the run), `status` (`ok` / `partial` / `skipped` / `error`), a `message` when there is something to report, `matches` when the `old` span occurred more than once in its paragraph, `para_found` when the edit landed in a paragraph other than the one its `para` named, and, when more than one edits file was given, `source` and `source_index`. With the 9b command's stdout redirected to a file, a one-line check:

```bash
$VENV_PYTHON -c "import json,sys; d=json.load(open(sys.argv[1])); print(d['status'], d['edits_applied'], 'applied,', d['edits_failed'], 'failed'); [print(r['edit_index'], r['status'], r.get('message',''), r.get('matches',''), r.get('source',''), r.get('source_index','')) for r in d['edit_results'] if r['status']!='ok' or r.get('matches',1)>1 or 'para_found' in r]" <TMPDIR>/apply_summary.json
```

If any edits failed, report them. Also check each result for a `matches` count above 1 — that edit landed on the first of several identical spans, so confirm it hit the intended one. A result with `para_found` was applied outside the paragraph its `para` named because the text occurs nowhere else: confirm that paragraph is the one meant. If `--normalize-nbsp` was used, note `nbsp_normalized` for the Step 12 disclosure. Then validate the file:
```bash
$VENV_PYTHON "$SKILL_DIR/ooxml_validate.py" <output.docx>
```
Exit 1 with diagnostic JSON means Word would call the file unreadable — fix before delivering.

## 9d. Citation hyperlinks (optional)

When the user asks for clickable / linked citations, add `hyperlink` edits to the same `edits.json` — one per citation, anchored to the citation text, using the verified URL (prefer ndlaw `absolute_url`, else the CourtListener URL, else the `url` from `cite_check.py`):
```json
{ "type": "hyperlink", "para": 12, "anchor": "2024 ND 45", "url": "https://www.ndcourts.gov/..." }
```
Hyperlinks are a **non-tracked formatting overlay** — they wrap existing text (no tracked change) and are skipped automatically if the anchor is already inside a link or a tracked change. Only link citations that **passed** verification; never link an unverified or flagged cite. Requires .docx output (not available in web/analysis-only mode).

The agent's job is: collect its own edits into JSON (1 Write call), run one command over that file and any file a delegated pass wrote (1 Bash call).
