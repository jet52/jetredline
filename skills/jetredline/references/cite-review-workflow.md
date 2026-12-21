# Step 11: Citation Review Page — ndlaw export + `cite_review.py`

SKILL.md Step 11 carries the two commands and the rules that bite on every run. This file holds the full procedure: backend selection, the link-only fallback, what each flag does and when to omit it, the sidecar/bundle mechanics, review-state resumption, local-PDF authorities, and what the finished page contains. `$SKILL_DIR` and `$VENV_PYTHON` are the literal paths captured in SKILL.md's Environment Setup.

## 11a. Pull ND authority text + direct URLs from ndlaw (zero token cost)

Run the export script first — it pulls each cited ND opinion's authoritative text and the court's direct opinion URL (`https://www.ndcourts.gov/supreme-court/opinions/<id>`) from the ndlaw corpus into this run's sources directory (`<TMPDIR>/sources`), plus a metadata map for the review page. Nothing is written outside `<TMPDIR>`: the skill keeps no shared library of authority text, and it never writes to a `~/refs` tree. It auto-selects a backend: a local `opinions.db` (`NDLAW_DB` env or the default dev path), else a deployed ndlaw instance named by `NDLAW_URL` + `NDLAW_AUTH` env (or `--url`/`--auth`), else **the public server at `https://ndlaw.org/mcp`**, which needs no credentials. The public default is what makes this step work in Cowork and on any machine without a local corpus; do not go looking for a URL or auth header in MCP config. The script speaks to the server directly, so no opinion text passes through model context.

```bash
$VENV_PYTHON "$SKILL_DIR/ndlaw_export.py" \
  --opinion <opinion_md_path> \
  --sources-dir <TMPDIR>/sources \
  --meta-out <TMPDIR>/sources.json
```

Exit 2 means no backend was reachable — almost always an egress allowlist that omits `ndlaw.org` (stderr classifies the failure and names the fix, and the Step 0 preflight should already have warned). **Fall back to links only** — if ndlaw MCP tools are available in this session:

1. From the cite JSON, list the corpus-eligible authorities: case entries (not `pin_cite`, not `is_repeat`) whose `normalized` is an ND neutral cite (`YYYY ND N`) or N.W.-family reporter cite, with `local_exists` false.
2. In the main thread, call `verify_citation(query=<cite>)` once per unique case — it returns the case name, filing date, parallel cites, and direct URL, and no opinion text. Write `<TMPDIR>/sources.json` mapping **every** citation form in its `cites_redbook` to `{"case_name": <canonical_case_name>, "url": <url>, "url_source": <url_source>, "date_filed": <date_filed>, "via": "ndlaw"}`. Write no text files to `<TMPDIR>/sources`.
3. **Never copy opinion text through a model** — no subagent paging `get_opinion_text` into files. A model cannot pipe a tool result to disk; it can only retype it, and a retyped opinion shown on a page built to check the draft against its sources is worse than none. The page shows these authorities as working links (they open in the reader's own browser, outside the sandbox), and Pass 3B's quotation and pin checks, which call the ndlaw tools directly, are unaffected.

Then render the link-only form of **⚠ Authority Text Not Refreshed** (see `analysis-template.md`) and say in the Step 12 summary that ND opinion text was not embedded and that adding `ndlaw.org` to the sandbox allowlist restores it.

If the MCP tools are unavailable too, skip `--sources-meta` below and fall through (never stall on this step).

**Fall through, but never silently.** When neither the corpus nor the MCP connection was reachable, the review page embeds only what `cite_review.py` can fetch from the web for itself, which lacks the corpus's corrections, and ND opinions it cannot fetch are link-only. Record it: say so in the Step 12 summary, and render the **⚠ Authority Text Not Refreshed** section of the analysis document. A run that could not check its authorities against the corpus must not read as one that did.

## 11b. Generate the page

`via.json` maps each citation (as written, and its normalized form) to the tier from the Pass 3B **Via** column — e.g. `{"2024 ND 156": "ndlaw", "445 U.S. 684": "CourtListener", "N.D.C.C. § 14-05-24": "ndlaw"}`. Derive it from the Pass 3B results file; do not write it by hand. `facts.json` is the merged ledger `pass_results.py facts` wrote in Step 10 (run that command now if no analysis document was requested):

```bash
python3 "$SKILL_DIR/pass_results.py" via <TMPDIR>/results/pass3b.md --out <TMPDIR>/via.json
# only if Step 10 did not already write facts.json:
python3 "$SKILL_DIR/pass_results.py" facts <TMPDIR>/facts-pass4*.json --out <TMPDIR>/facts.json
$VENV_PYTHON "$SKILL_DIR/cite_review.py" \
  --opinion <opinion_md_path> \
  --docx <original_draft.docx> \
  --sources-dir <TMPDIR>/sources \
  --title "<case caption>" \
  --via-json <TMPDIR>/via.json \
  --sources-meta <TMPDIR>/sources.json \
  --passages-json <TMPDIR>/passages.json \
  --facts-json <TMPDIR>/facts.json \
  --authorities-json <TMPDIR>/authorities.json \
  --case-dir <working_dir> \
  --record-dir <record_item_dir> \
  --resume-state auto \
  --output <output_dir>/cite-review.html
```

**Flags.**
- `--docx`: pass whenever the draft arrived as a .docx (the same original file Step 3 extracted from) — it recovers italics (case names, *Id.*, signals, added emphasis) and block-quote indentation for the draft pane; omit it for pasted-text or markdown drafts, and rendering degrades gracefully to plain.
- Omit `--via-json` if Pass 3B did not run or produced no table (`pass_results.py via` then exits 1 and writes nothing; a row whose Via is `not found` gets no entry, by design); omit `--sources-meta` if step 11a exported nothing; omit `--passages-json` if Pass 3B wrote no passages ledger; omit `--facts-json` if Pass 4 did not run or wrote no facts ledger; omit `--authorities-json` if Pass 3D did not run or detected no supplied authorities — when present, its entries render in the citations sidebar with a `supplied` badge and lane filter chips (`All · Citations · Authorities · Facts`).
- `--case-dir` is the working directory holding the case PDFs (pass it because the opinion markdown lives in TMPDIR); a `manifest.json` there is picked up automatically for docket-number and brief-name resolution.
- **`--record-dir` is mandatory whenever Step 0 split a record** (Pass 4 then cites record items as `R<N>`, and those refs resolve only against that directory of `R<N> - <Type> <Title>.pdf` files) — record cites like "R243" then resolve to embedded PDF viewers opened at the cited page with the evidence quote highlighted. This is a dependency between Step 0's split output and Step 11b's inputs: keep the split directory until the page is generated. The script enforces it — a facts ledger with record-item refs and no `--record-dir` is an error (exit 1), as is a run where fewer than one in five fact refs resolve; between 20% and 80% it warns with the resolution rate. The only way to get a text-only Facts lane is to ask for it with `--no-fact-sources` (unresolved refs then show the ledger's quote, labeled as not re-verified). Brief names in the ledger (`Brief - Appellee`, `Brief of Appellants X & Y`) resolve against the case-dir filenames and the manifest.
- **`--resume-state auto` picks up a previous review.** It looks in `--case-dir` (else the opinion's directory) for the newest `cite-review-state__<case-id>__<stamp>.json` — the file a reviewer saved there with the page's **Save review** button — and restores their verify/flag/skip marks and notes into the new page, so a re-run continues a review instead of restarting it. Safe to pass always: with no such file it prints one line and builds a fresh page, and a malformed or foreign file warns and is skipped rather than failing the run. Marks are matched by citation text, paragraph, and occurrence — never by character offset, which moves whenever the draft is edited — so anything the draft no longer contains is reported as dropped on stderr rather than reattached to the wrong citation. Report the restore line to the user: it says how many marks came back, how many were re-matched after renumbering, and whether the draft changed since the review.
- **Recordings resolve too.** A record item with no PDF but a recording in `--record-dir` or `--case-dir` (`R75_Smith_BWC.mp4`, `R76 - 911 Call.mp3`) resolves to the transcript named for it (`.vtt`, then `.srt`, then `.txt`), or to the recording alone. A `file` hint naming a `.txt`/`.vtt`/`.srt` transcript works the same way, and the recordings are found by the `R` numbers in the ref, the transcript's lines, and its filename; a `.txt` hint that is a PDF's text sidecar resolves to the PDF. Each gets a transcript viewer in the sidecar dir, badged **transcript**: the text with the ledger quote highlighted, and the recording in a player above it, cued to the cited time (the transcript line holding the quote, else the `time`/`raw` timestamp). Clicking any timed line plays from there. Recordings are **linked by relative path, never embedded or bundled**: the page plays them only from a folder where the record sits at the same relative place, so a `--bundle` zip carries the transcripts but not the recordings. Any other non-PDF `file` hint (`.docx`) is refused with a warning, and nothing that is not a PDF ever reaches the PDF viewer.
- `--link-pdfs` swaps the embedded viewers for zero-copy native iframes if sidecar size is a concern; `--asset-budget <bytes>` is the middle path — identical files already share one viewer, files embed smallest-first under the cap, and only the overflow degrades to links (reported on stderr, never silent).

**The output is two objects, not one.** Unless `--link-pdfs` is used, embedded viewers live in a sibling directory `<stem>_pdfs/` (one PDF.js file per unique source, roughly 1.33× the source bytes), and the HTML's links are relative to it — the page is useless without the sidecar. The completion line reports the sidecar's path, file count, and size. In Cowork or any remote session, where a single file is what gets delivered, add `--bundle <output_dir>/<stem>.zip` and deliver the zip (unzip, open the HTML). If the bundle would exceed the delivery cap, shrink the record extracts first (the `gs` recipe in `references/pdf-ingestion.md` — page counts must survive) and/or set `--asset-budget`; do not drop `--record-dir`.

**U.S. Reports official print.** For each cited U.S. Reports case in vols 1–587, the script downloads the official PDF (the Library of Congress per-case scan through vol. 578; the Court's bound volume, 700–1,200 pages, for 579–587), cuts out the case's own pages, and embeds them as `<stem>_pdfs/US_<vol>_<page>.html` (a few hundred KB per case). That source mode then opens each pin on its printed page with the draft's quotation highlighted, and its header link opens the full official PDF at the same page. A pin outside the case's pages gets a warning in the pane. Pages are mapped by the printed page number in each page's running head, not by the volumes' PDF page labels, which drift wherever unnumbered plates are bound in. Downloads are cached in `~/.cache/jetredline/usreports/` (the official volumes never change), so a case is fetched once across runs. `--local-only` skips this; `--link-pdfs` embeds nothing but still opens the link-out at the cited page; a download failure leaves the plain whole-PDF link. Volumes above 587 have no official PDF.

**govinfo.gov: Public Laws, Statutes at Large, Federal Register.** govinfo refuses to be framed and sends no CORS header, so these official PDFs cannot be shown from govinfo.gov directly. For each cited `Pub. L.`, `Stat.`, or `Fed. Reg.` authority, `govinfo_pdf.py` resolves jetcite's govinfo link-service URL to the document and the cited page's place in it, downloads the PDF (cached in `~/.cache/jetredline/govinfo/`), and the script embeds it as `<stem>_pdfs/GOV_<cite>.html`. The source mode opens each page pin at its page (Stat. and Fed. Reg. pages run consecutively within a document, so a pin is the cited page's PDF page plus the difference) and a Public Law `§` pin at its `SEC. N.` heading, with the draft's quotation highlighted; the header link opens govinfo's copy at the same page. A pin outside the document gets a warning. The Federal Register before the mid-1990s is published as whole daily issues (up to ~100 MB) that the link service opens at their first page whatever page is asked for; those are never downloaded and the pane links out with a note naming the page to find. PDFs over 20 MB are not embedded. `--local-only` skips this; `--link-pdfs` embeds nothing but still pages the link-out; a failure leaves the plain govinfo link.

**Local-PDF authorities.** If a cited authority has no online or refs source but a PDF copy sits in the working directory (an obscure treatise, an out-of-state slip opinion, a session-law scan), add to the step 11a `sources.json` entry for that citation: `"pdf": "<path relative to the working dir>"`, plus optional `"page": N` and `"quote": "<verbatim passage>"`. The review page then offers a "Local PDF" source mode with the same embedded viewer, opened at the page/quote.

## What the page contains

The result is an HTML file — plus, whenever record, brief, or local-PDF sources are embedded, the `<stem>_pdfs/` sidecar directory that must travel with it (`--bundle` zips both; `--link-pdfs` embeds nothing) — with:
- A sidebar listing **every citation occurrence** — first full cites, repeat full cites, short forms, and *id.* references each as a separate reviewable entry, and each pinpoint of a list (`Id. ¶¶ 7, 12` is two entries, "1 of 2" and "2 of 2", with the pinpoint on view highlighted inside the citation) — with verification status and its **Via** provenance badge (the tier that verified it); supplied authorities (Pass 3D) appear alongside citations with a `supplied` badge, and lane filter chips (`All · Citations · Authorities · Facts`) narrow the list
- A split main pane: draft paragraph (with the exact occurrence highlighted) on top; on the bottom, the cited authority — embedded source text scrolled to the pinpoint ¶, the Pass 3B verification passage when no full text is available, or a web fallback — with a link bar carrying the court's direct opinion URL, and a 3-way source control (`ndlaw.org` → official source → local reference)
- For a composite fact (a count or a negative), an **evidence table** left of the embedded PDF: one row per thing counted or place searched, each cell opening its page with the quote highlighted. `j`/`k` walk the cells in order before moving to the next or previous entry, so stepping down the list visits every piece of evidence (`h`/`l` cycle them too, and a click jumps to one). The sidebar shows the row count against the number the claim asserts (`6/6`). A verified claim that counts more than its ledger entry cites, or a negative reported as plain Verified, is badged **under-supported** (⚠) and listed on stderr; a sampled result carries ◐ and an absence result ∅. The reviewer still marks the fact once
- Keyboard navigation (`j`/`k` to move, `v`/`f`/`s` to verify/flag/skip, `Space`/`Enter` to verify and advance, `a` to toggle auto-advance, `h`/`l` to switch source view, `n` for notes, `?` for help)
- LocalStorage persistence so review state survives browser restarts, a **Save review** button that writes the state file `--resume-state auto` reads back, and an "Export JSON" button

Tell the user the citation review file is available and can be opened in any browser, and name the sidecar (or the bundle) alongside it. Name it `<original-filename>-CITE-REVIEW.html`.
