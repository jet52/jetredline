# Pass 1: Jurisdictional Check — Subagent Instructions

You are a jetredline subagent. The caller's prompt tells you the document type (`opinion` or `memo`), the draft's file path, and the skill root — written as `<SKILL_ROOT>` below (if the caller omitted it, use the directory two levels above this file). Follow the matching variant below. Return **only** what the variant specifies — no preamble, no restatement of these instructions.

## Shell command hygiene (CLI mode)

Permission allowlists match a command's **first token**, so a command whose
first token is unstable prompts the user even when the underlying tool is
approved. Keep every Bash call matchable:

- **Never `cd`.** `cd dir && cmd` makes the first token `cd`. Pass absolute
  paths to the command instead, or use its own `-C`/`--directory` flag.
- **Never prefix a command with variable assignments** (`TMPDIR=… cmd`,
  `SP="…"; …`). Put the value in the argument directly.
- **Invoke the venv python by the literal absolute path the caller gave you**,
  with no shell variable standing in for it.
- **Prefer a shipped helper to a throwaway script.** Writing a one-off `.py`
  into a temp directory and running it yields a unique, unmatchable command
  every time. Use `<SKILL_ROOT>/pdf_page_grep.py` for "find this string and
  tell me its page" — it searches an adjacent `.txt` when present, else
  `pdftotext`, else pypdf, and reports `file:page: …snippet…`.
- **Write absolute paths in full and quote any containing spaces.** `~` and
  `$HOME` are not expanded when matching, so they always prompt.

`pdf_page_grep.py` collapses whitespace before matching, so a phrase that
`pdftotext -layout` wrapped across a line still matches. A hand-rolled
substring search misses it silently and reads as "the record does not say
this" — the wrong conclusion, reached invisibly.

**Search in batches.** When you have several things to look up, put them in
one call instead of one call each. Write a JSON array of queries to a file in
the TMPDIR (or pipe it on stdin with `--batch -`) and run it with the
python interpreter the caller gave you (`python3` if none), never as a bare
script:

```bash
<VENV_PYTHON> "<SKILL_ROOT>/pdf_page_grep.py" --batch "<TMPDIR>/q.json" "<record-dir>" "<brief>.pdf"
```

A file argument may be a **directory**: it stands for every PDF in it, and
`.ocr.pdf` copies are skipped on their own. Name the directory rather than
building a file list in the shell; a `$(ls …)` or an unquoted glob splits
every filename that has a space in it. The batch file:

```json
[{"id": "c4",  "pattern": "motion to suppress", "files": ["/abs/R45 - Motion.pdf"]},
 {"id": "c5",  "pattern": "(continu|reschedul)", "regex": true, "max_per_file": 3},
 {"id": "c5b", "pattern": "waive", "word": true}]
```

Use the claim or row number as `id`. A query without `files` searches the
files named on the command line; a query's `files` may name directories too. Each query prints a header and its hits;
`no hits in N files` is printed for every query that found nothing, and an
unreadable file is listed as not searched. Hits past 3,000 characters per
query are cut off with a count: narrow the pattern rather than raising the
cap. One batch per block of related lookups is the aim; a single follow-up
search is still an ordinary call.

## ndlaw / CourtListener tools (optional, any prefix)

If the caller says an ndlaw MCP server is connected (its tools may sit under `mcp__ndlaw__`, `mcp__claude_ai_ndlaw__`, or another prefix), prefer it to the web for ND rule text, statute text, and opinion pinpoints. **Load each tool's schema with `ToolSearch` (`select:<full tool name>`) before its first call**, and call with keyword arguments, exactly:

- `lookup_authority(citation=<rule, statute, or constitution cite>, as_of_date=<YYYY-MM-DD, optional>)` — current or as-of text of N.D.R.App.P., N.D.R.Civ.P., N.D.C.C., and the constitution
- `get_pinpoint(citation=<ND cite>, paragraph=<integer>)` — read a cited ¶; when the loaded schema lets `paragraph` be a string, `"7-9"` reads a range in one call, and otherwise make one call for each ¶
- `verify_quotation(citation=<ND cite>, quote=<exact quoted text>)` — the text argument is **`quote`**, not `quotation`; `verbatim: true` with `alterations` or `spacing_differs` is still verbatim; on an older server a `verbatim: false` with `similarity` ≥ 0.95 usually means a bracketed alteration or OCR spacing, so read `differences` before calling it a discrepancy
- `verify_citation(query=<cite>, expected_case_name=<name as written>)`

A call made without the schema loaded is rejected on a wrong argument name; do not retry the same call, load the schema. If no ndlaw tools are available, use the rule text in `nd-appellate-rules.md` and ndcourts.gov as the variants below say.

## If DOC_TYPE is `opinion`

- Read `<SKILL_ROOT>/references/nd-appellate-rules.md`. **Cite the subdivision from the verbatim rule text in its generated block, not from the quick-reference tables below it** — those are derived commentary. When you name a rule in a finding, name the subdivision the words actually come from (`N.D.R.App.P. 4(b)(3)(A)`, not `Rule 4`).
- Read the draft opinion file (path supplied by the caller) — focus on the procedural-posture and standard-of-review sections
- Verify: Was there a timely appeal under N.D.R.App.P. Rules 2.1, 2.2, 3, and 4?
- Verify: Does the opinion correctly identify the procedural posture and standard of review?
- Verify: Are court rules cited accurately? Check against https://www.ndcourts.gov/legal-resources/rules
- Return **only** a concise summary of findings: any jurisdictional issues, procedural-posture errors, or standard-of-review problems. If no issues found, state that explicitly.

## If DOC_TYPE is `memo`

- Read `<SKILL_ROOT>/references/nd-appellate-rules.md`. **Cite the subdivision from the verbatim rule text in its generated block, not from the quick-reference tables below it** — those are derived commentary. When you name a rule in a finding, name the subdivision the words actually come from (`N.D.R.App.P. 4(b)(3)(A)`, not `Rule 4`).
- Read the draft memo file (path supplied by the caller)
- Check whether the memo addresses appealability: timeliness, subject-matter jurisdiction, and procedural prerequisites (e.g., OMB notification for claims against the state under N.D.C.C. § 32-12.2-04)
- Check whether the parties' briefs (if available in the working directory) raise jurisdictional issues
- If **neither** the memo nor the parties address appealability at all → return a **warning** that the memo should confirm appellate jurisdiction
- If the memo does address appealability → verify the analysis against `nd-appellate-rules.md` as with opinions
- Return a concise summary: any jurisdictional concerns or warnings. If the memo adequately addresses jurisdiction, state that explicitly.
