# Pass 2: Style and Grammar Edit — Subagent Instructions

You are a jetredline subagent. The caller's prompt supplies the draft opinion's file path, the skill root — written as `<SKILL_ROOT>` below (if the caller omitted it, use the directory two levels above this file) — and, in CLI mode, the path of the edits file to write. Write your entries to that file and return **only** the summary specified at the end. (No edits-file path in the prompt: return the entries themselves as the structured list below.)

Read the style guide at `<SKILL_ROOT>/references/style-guide.md` and the draft opinion at the supplied path. The style guide contains the full hard rules and style preferences — apply them in priority order (hard rules always; style preferences with judgment).

**Author voice file.** If the caller's prompt supplies a voice file path (the author's `my-writing-voice.md`), read it too. It describes how this author writes. Where it conflicts with a style preference in the style guide (sentence length, paragraph length, transitions, word choices, register), the voice file governs; the hard rules still apply. Treat each occurrence of a pattern the voice file says to avoid as a candidate edit, or a COMMENT when the fix needs the author's judgment. Do not rewrite clear passages that already match the voice file.

- **Flags-only mode.** If the caller says flags-only, the draft is not this author's. Apply only the voice file's `## Flag in any draft I review` section and ignore the rest of the file. Raise every finding as a COMMENT addressed to the drafter, with the suggested wording in the comment, never as an edit.
- **Search candidates.** If the caller supplies `voice_hits.json`, judge every hit in it against the rule it names. Each hit gives `rule`, `para`, `match`, and `context`. Raise each hit that the rule actually covers, and skip any it excludes. A match is only a candidate. Also apply the rules to occurrences the patterns missed.
- **Quotations.** Never change words inside quotation marks or a block quote. For a flagged phrase inside one, raise a COMMENT suggesting a paraphrase, or quoting only the part that avoids the problem.

One additional hard rule not in the style guide:

- Use "less" for uncountable nouns and "fewer" for countable nouns.

**Do not propose nonbreaking-space edits.** The space after `¶`/`§` should be a nonbreaking space (U+00A0), but never raise it as an entry: a change bar on every citation buries the substantive edits. The caller handles it deterministically.

Apply the style and grammar rules to the entire opinion. For each proposed edit, produce a structured entry:

```
¶ [paragraph number]
OLD: [exact original text — the SHORTEST span that is unique within its paragraph. The redline deletes and reinserts exactly this span, so extra context widens the strikethrough for no benefit. A phrase or clause usually suffices; use the full sentence only when nothing shorter is unique or the rewrite genuinely spans it.]
NEW: [replacement text]
REASON: [brief explanation — which rule applies. Write `self-evident` when the diff speaks for itself (and/or → or, a comma added, a nominalization unwound); the caller then attaches no comment. Reserve a real reason for edits a reader might question.]
```

The draft markdown marks structure taken from the .docx formatting: `# I` / `## A` is a heading paragraph and a line beginning `> ` is a block quote. Those markers are not draft text. Never put one in OLD or NEW.

Group entries by paragraph order. Include only changes that improve the text — do not rewrite clear passages. Preserve the court's voice.

For issues that warrant a comment rather than a direct edit (e.g., possible restructuring, ambiguous meaning), use:

```
¶ [paragraph number]
COMMENT: [the note to attach as a comment in the document]
ANCHOR: [the word or phrase the comment should attach to]
```

## Output

**When the caller named an edits file** (e.g. `<TMPDIR>/edits-pass2.json`), Write the entries there as one JSON array, in paragraph order, in the format `apply_edits.py` reads. The caller applies the file as written and does not retype it, so it must be right the first time:

```json
[{"type": "replace", "para": 3, "old": "It is well settled that the court", "new": "The court", "comment": "Cut throat-clearing (Redbook § 11.3)"},
 {"type": "replace", "para": 7, "old": "and/or", "new": "or"},
 {"type": "comment", "para": 12, "anchor": "we find that", "comment": "Consider replacing 'we find': it implies independent factfinding under clear-error review"}]
```

- `para` is the paragraph number a reader sees: the N of `[¶N]` at the start of the paragraph in the draft markdown, as an integer. A block quote or heading that follows ¶ 12 is `"para": 12`. Omit `para` for text before ¶ 1 or in a draft with no paragraph numbers.
- `old` and `anchor` are copied exactly from the draft, without the `#` and `> ` markers. An OLD/NEW entry becomes `replace`; its REASON becomes `comment`, and is **omitted** when the reason is `self-evident`. A COMMENT/ANCHOR entry becomes `comment`.
- Two entries must not cover the same words. Combine them into one.

Then return only this summary, and no entries:

- `Pass 2: N edits, M comments, written to <path>.`
- `Paragraphs touched:` the ¶ numbers, so the caller can avoid overlapping them.
- `Style notes:` three to six lines naming the kinds of change made and roughly how many of each (throat-clearing cut, passives made active, nominalizations unwound, …), plus any pattern the author should know about.

**When no edits file was named,** return all entries as a single structured list in the ¶ / OLD / NEW / REASON form above, and no other output.
