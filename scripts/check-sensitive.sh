#!/usr/bin/env bash
# check-sensitive.sh — scan pushed commits for likely confidential ND-court data.
# Invoked by .githooks/pre-push; bypass with `git push --no-verify`.
#
# Two kinds of text are scanned for every pushed commit: the lines it adds,
# and its commit message. Messages matter as much as code: of four matters
# this repo once named before their opinions were released, three were named
# in commit messages (a party name followed by "session" or "redline"), which
# an added-lines-only scan never read.
#
# Checks:
#   1. ND Supreme Court docket numbers (20000000-20269999)
#   2. ND district-court docket numbers (NN-YYYY-XX-NNNNN)
#   3. Confidential-case captions (adoption, TPR, juvenile initials)
#   4. Binary documents being added (.pdf, .docx, ...)
#   5. Matters on this machine: docket numbers and party names read, at push
#      time, from the case folders (default ~/Work). The list is built fresh
#      on every push and never written into the repo. A matter whose docket
#      has an opinion in the local ndlaw corpus is released and is skipped.
#   6. Commit messages only: a name joined to work-product words ("Smith
#      redline", "Jones session", "Doe draft"), and any case caption
#      that is not a released ND opinion in the local corpus or a stock
#      placeholder (Smith v. Jones, Doe v. Roe).
#
# Local configuration (never committed), in ~/.config/jet-sensitive/:
#   case-dirs   one directory per line to read matters from (default ~/Work;
#               JET_CASE_DIRS, colon-separated, adds more)
#   terms.txt   extra literal terms to block, one per line
#   ignore.txt  terms or captions never to flag, one per line
# The ndlaw corpus is found at $NDLAW_DB, ~/code/ndlaw-dev/opinions.db, or
# ~/code/ndlaw-mcp/opinions.db. Without it, every local matter is treated as
# unreleased and every caption in a message is flagged.

set -euo pipefail

ZERO="0000000000000000000000000000000000000000"
errors=0

# Placeholders used in our own docs; do not flag.
PLACEHOLDER_DOCKETS='20990001|20990002|20990003|20990004|20000000|12345678|99999999'
PLACEHOLDER_DC='00-0000-CV-00000'

# Allow repo-local additions: one literal regex per line in .sensitive-check-allow
ALLOW_FILE=".sensitive-check-allow"
allow_grep() {
  if [ -f "$ALLOW_FILE" ]; then
    grep -vE "$(paste -sd '|' "$ALLOW_FILE")" || true
  else
    cat
  fi
}

TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT

# Checks 5 and 6. Python (stdlib only) for the folder walk, the corpus
# lookups and the caption parsing; reads the scanned text from argv[1]
# (added lines) and argv[2] (commit messages), prints one finding per line.
read -r -d '' MATTER_CHECK <<'PY' || true
import os, re, sqlite3, sys
from pathlib import Path

added = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
messages = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace")
home = Path.home()
cfg = home / ".config" / "jet-sensitive"

def lines_of(name):
    p = cfg / name
    if not p.is_file():
        return []
    return [l.strip() for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.lstrip().startswith("#")]

ignore = set(lines_of("ignore.txt"))

db = None
for cand in (os.environ.get("NDLAW_DB"), home / "code/ndlaw-dev/opinions.db",
             home / "code/ndlaw-mcp/opinions.db"):
    if cand and Path(cand).is_file():
        try:
            db = sqlite3.connect(f"file:{cand}?mode=ro", uri=True)
            db.execute("select 1 from opinions limit 1")
            break
        except sqlite3.Error:
            db = None

def released_docket(d):
    return bool(db and db.execute(
        "select 1 from opinions where docket_number = ? limit 1", (d,)).fetchone())

# Words that name no one: legal entities, places, roles, and file-name parts.
GENERIC = set("""State County City Estate Interest Matter Guardianship
Conservatorship Department Dept Bureau Board Insurance Company Corporation
Corp Services Service Transportation Workforce Safety Human Health North
Dakota Trust Bank Farms Farm Construction Constr Properties Investments
Holdings Partners Partnership Association Assoc Township School District
Public Commission Industrial Energy Resources Minerals Mineral Land Group
Family Living Credit Serv Financial Federal National United States America
Mutual Home Homes Center Medical Hospital Clinic Care Valley Lake River Water
Ranch Electric Power Cooperative Disciplinary Petition Application Juvenile
Adoption Commissioner Director Secretary Attorney General Office Court Clerk
Judge Supreme Fargo Bismarck Minot Grand Forks Burleigh Cass Ward Stark Morton
Mandan Dickinson Jamestown Williston Inc Others Unknown Persons Heirs Opinion
Memo MemoPacket Packet Bench Highlight Summary Draft Redline REDLINE ANALYSIS
CITE REVIEW Combined Comparison Legis Assembly Legislative Landowners NDIC
NDDOT NDDHHS WSI""".split())
# Surnames too common to block as bare words: flagged only in a caption.
COMMON = set("""Smith Johnson Anderson Olson Peterson Nelson Larson Miller
Hanson Erickson Schmidt Wagner Brown Jones Williams Wilson Davis Martin
Thompson White Baker Hall Allen King Wright Scott Green Greene Adams Clark
Lewis Walker Young Moore Taylor Thomas Jackson Harris Lee Martinez Robinson
Garcia Lopez Hill Lake Newman Hess Paul Doe Roe""".split())

dirs = [d for d in os.environ.get("JET_CASE_DIRS", "").split(os.pathsep) if d]
dirs += lines_of("case-dirs")
if not dirs:
    dirs = [str(home / "Work")]

DOCKET = re.compile(r"(?<!\d)(20\d{6})(?!\d)")
CAPFILE = re.compile(r"([A-Za-z][A-Za-z.&'-]*?)-v-([A-Za-z][A-Za-z.&'-]*?)"
                     r"(?=_|\.|$| |-(?:ANALYSIS|CITE|Opinion|Memo|REDLINE))")
matters = {}
for root in dirs:
    root = Path(root).expanduser()
    if not root.is_dir():
        continue
    base = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).parts) - base
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and not d.endswith("_pdfs")]
        if depth >= 3:
            dirnames[:] = []
        for name in [Path(dirpath).name] + dirnames + filenames:
            dockets = DOCKET.findall(name)
            for d in dockets:
                words = matters.setdefault(d, {})
                for m in CAPFILE.finditer(name):
                    sides = [[w for w in re.split(r"[-.]", s) if w]
                             for s in m.groups()]
                    for i, side in enumerate(sides):
                        opp = sides[1 - i]
                        for w in side:
                            if len(w) >= 4 and w[:1].isupper() and w not in GENERIC:
                                words.setdefault(w, set()).update(
                                    o for o in opp if len(o) >= 2)

terms = []   # (label, compiled regex)
for d, words in sorted(matters.items()):
    if d.startswith("2099") or released_docket(d):
        continue
    terms.append((f"docket {d}", re.compile(rf"(?<!\d){d}(?!\d)")))
    for w, opp in sorted(words.items()):
        if w in ignore:
            continue
        if w in COMMON:
            # A common surname only in this matter's own pairing (the
            # surname against the other party named in the folder), never
            # against a stock placeholder opponent.
            o = "|".join(re.escape(x) for x in sorted(opp)) or "[A-Z]\\w+"
            pat = (rf"\b{w}(?:,? et al\.)? v\. (?:[\w.]+ ){{0,2}}(?:{o})\b"
                   rf"|\b(?:{o})(?:,? et al\.)? v\. (?:[\w.]+ ){{0,2}}{w}\b"
                   rf"|\b{w}-v-(?:{o})\b|\b(?:{o})-v-{w}\b")
        else:
            pat = rf"\b{re.escape(w)}\b"
        terms.append((f"party name {w} (docket {d})", re.compile(pat)))
for t in lines_of("terms.txt"):
    if t not in ignore:
        terms.append((f"term {t}", re.compile(re.escape(t))))

findings = []
for label, rx in terms:
    for src, text in (("added line", added), ("commit message", messages)):
        for line in text.splitlines():
            if rx.search(line):
                findings.append(f"5|{label} in {src}: {line.strip()[:120]}")
                break

# 6a. Work-product phrasing in a message: a name and a word for chambers work.
TOOLS = set("""Claude Cowork Code Opus Sonnet Fable Haiku Mythos Web Chrome
Python Word Pass Projects Desktop Terminal New This That The Each One Every
Same Previous Next Last First Second Audit Review Test Main Bench Interactive
Remote Local Cloud Its Their Our Your Any Earlier Later Prior Final Another
Single Long Short Real Sample Example Fictional Placeholder Debug Live Fresh""".split())
WORK = re.compile(r"\b((?:[A-Z][\w.'’&-]+ v\. )?([A-Z][\w'’-]+)) "
                  r"(redline|redlines|session|draft|drafts|bench memo|memo|case folder)\b")
for line in messages.splitlines():
    for m in WORK.finditer(line):
        if m.group(2) in TOOLS or m.group(1) in ignore:
            continue
        findings.append(f"6|matter named with work product ({m.group(0)!r}) in "
                        f"commit message: {line.strip()[:120]}")

# 6b. A caption in a message that is not a released ND opinion.
PLACEHOLDER = re.compile(r"^(Smith|Doe|Roe|Jones|Party|Example|Alpha|Gamma|"
                         r"Acme|Plaintiff|State) v\. (Smith|Doe|Roe|Jones|Party|"
                         r"Example|Beta|Delta|Acme|Defendant|State|Brown)$")
CAPTION = re.compile(r"\b((?:State ex rel\. )?[A-Z][\w.'’&-]+(?: [A-Z][\w.'’&-]+){0,3}"
                     r") v\. ([A-Z][\w.'’&-]+(?: [A-Z][\w.'’&-]+){0,3})")
def released_caption(a, b):
    if not db:
        return False
    keys = [s.split()[-1].strip(".,") for s in (a, b)
            if s.split()[-1] not in ("State", "Dakota")]
    if not keys:
        return True
    q = ("select 1 from opinions where " +
         " and ".join(["case_name like ?"] * len(keys)) + " limit 1")
    return bool(db.execute(q, [f"%{k}%" for k in keys]).fetchone())
seen = set()
for line in messages.splitlines():
    for m in CAPTION.finditer(line):
        cap = f"{m.group(1)} v. {m.group(2)}"
        if cap in seen or cap in ignore or PLACEHOLDER.match(cap):
            continue
        seen.add(cap)
        if not released_caption(m.group(1), m.group(2)):
            findings.append(f"6|caption not found as a released ND opinion "
                            f"({cap}) in commit message: {line.strip()[:120]}")

if not db:
    findings.append("note|no local ndlaw corpus found: released matters "
                    "cannot be told apart, so every caption is flagged")
print("\n".join(findings))
PY

# Arguments are git-log revision arguments, passed separately: a new ref is
# scanned as `<sha> --not --remotes`, which git rejects if quoted as one word.
# That is how every new branch and tag once went unscanned — git log failed,
# its error was discarded, and an empty diff passed. A git failure now fails
# the push instead.
scan_range() {
  local log msgs
  if ! log=$(git log --format='' -p "$@" -- . ":(exclude)$ALLOW_FILE" 2>&1); then
    echo "[pre-push] could not read the commits being pushed ($*):"
    echo "$log" | sed 's/^/  /'
    errors=$((errors+1))
    return
  fi
  if ! msgs=$(git log --format='%B' "$@" 2>&1); then
    echo "[pre-push] could not read the commit messages being pushed ($*):"
    echo "$msgs" | sed 's/^/  /'
    errors=$((errors+1))
    return
  fi

  # Added lines only (diff +...), excluding the allow file itself: it is the
  # rulebook, so every pattern it lists reads as a hit against its own rules
  # and a new exemption can never be pushed. Commit messages are scanned
  # alongside them for checks 1-3.
  local added scanned
  added=$(echo "$log" | grep -E '^\+' || true)
  scanned=$(printf '%s\n%s\n' "$added" "$msgs")

  # 1. ND Supreme Court docket 2000-2026 series
  local sc_hits
  sc_hits=$(echo "$scanned" \
    | grep -oE '(^|[^0-9])20(0[0-9]|1[0-9]|2[0-6])[0-9]{4}([^0-9]|$)' \
    | grep -oE '20[0-9]{6}' \
    | grep -vE "^($PLACEHOLDER_DOCKETS)$" \
    | allow_grep | sort -u || true)
  if [ -n "$sc_hits" ]; then
    echo "[pre-push] possible real Supreme Court docket(s):"
    echo "$sc_hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 2. ND district-court docket NN-YYYY-XX-NNNNN
  local dc_hits
  dc_hits=$(echo "$scanned" \
    | grep -oE '(^|[^0-9-])[0-9]{1,2}-20(0[0-9]|1[0-9]|2[0-6])-[A-Z]{2}-[0-9]{1,5}([^0-9]|$)' \
    | grep -oE '[0-9]{1,2}-20[0-9]{2}-[A-Z]{2}-[0-9]{1,5}' \
    | grep -vE "^$PLACEHOLDER_DC\$" \
    | allow_grep | sort -u || true)
  if [ -n "$dc_hits" ]; then
    echo "[pre-push] possible real district-court docket(s):"
    echo "$dc_hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 3. Confidential-case captions
  local cap_hits
  cap_hits=$(echo "$scanned" \
    | grep -iE 'Adoption[- ]of[- ][A-Z]{2,5}\b|\bIn re [A-Z]{2,5}\b|Interest of [A-Z]\.|Termination[- ]of[- ]Parental' \
    | grep -vE 'Example|Sample|Placeholder' \
    | allow_grep | head -5 || true)
  if [ -n "$cap_hits" ]; then
    echo "[pre-push] possible confidential-case caption(s):"
    echo "$cap_hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 4. Binary documents being added
  local bins
  bins=$(git log --format='' --diff-filter=A --name-only "$@" \
    | grep -iE '\.(pdf|docx|doc|rtf|xlsx|pptx)$' \
    | allow_grep || true)
  if [ -n "$bins" ]; then
    echo "[pre-push] binary document(s) being added:"
    echo "$bins" | sed 's/^/  /'
    errors=$((errors+1))
  fi

  # 5-6. Matters on this machine; matter references in commit messages.
  printf '%s\n' "$added" > "$TMPD/added"
  printf '%s\n' "$msgs" > "$TMPD/msgs"
  local matter_out
  if ! command -v python3 >/dev/null 2>&1; then
    echo "[pre-push] python3 not found: local-matter and commit-message checks did not run."
    errors=$((errors+1))
    return
  fi
  if ! matter_out=$(python3 -c "$MATTER_CHECK" "$TMPD/added" "$TMPD/msgs" 2>&1); then
    echo "[pre-push] local-matter check failed to run:"
    echo "$matter_out" | sed 's/^/  /'
    errors=$((errors+1))
    return
  fi
  local hits notes
  hits=$(echo "$matter_out" | grep -E '^[56]\|' | cut -d'|' -f2- | allow_grep || true)
  notes=$(echo "$matter_out" | grep -E '^note\|' | cut -d'|' -f2- || true)
  [ -n "$notes" ] && echo "$notes" | sed 's/^/[pre-push] note: /'
  if [ -n "$hits" ]; then
    echo "[pre-push] possible reference(s) to unreleased matters:"
    echo "$hits" | sed 's/^/  /'
    errors=$((errors+1))
  fi
}

while read -r local_ref local_sha remote_ref remote_sha; do
  [ "$local_sha" = "$ZERO" ] && continue  # branch deletion
  if [ "$remote_sha" = "$ZERO" ]; then
    # New branch or tag: scan local commits not reachable from any existing remote
    scan_range "$local_sha" --not --remotes
  else
    scan_range "$remote_sha..$local_sha"
  fi
done

if [ $errors -gt 0 ]; then
  echo
  echo "[pre-push] $errors sensitive-content check(s) failed."
  echo "[pre-push] Review above. A false positive: add it to ~/.config/jet-sensitive/ignore.txt"
  echo "[pre-push] (local) or .sensitive-check-allow (repo), or bypass once with: git push --no-verify"
  exit 1
fi
