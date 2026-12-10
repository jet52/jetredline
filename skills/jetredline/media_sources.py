#!/usr/bin/env python3
"""Transcript and media sources for the citation review page.

A record item can be a recording: a body-camera video, a 911 call, an
interview. The record then holds the media file, and the case directory may
hold a transcript of it. A fact checked against such an item has no PDF
behind it, so the PDF.js viewer cannot show it. This module gives it a viewer
of its own: the transcript as text, the cited passage highlighted, and the
recording in a player above it, cued to the cited time. Clicking any
timestamped line seeks the player there.

Transcript formats, best first:

- **WebVTT** (``.vtt``) or **SubRip** (``.srt``), one file per recording,
  named to match it (``R75_Smith_BWC.vtt`` beside ``R75_Smith_BWC.mp4``).
  Every cue carries its own start time, so seeking is exact.
- **Timestamped text** (``.txt``/``.md``). Lines are read for a leading
  timestamp in the layouts machine transcripts use; a line naming a record
  item before a file time (``14:02:10  R76  0:00:00  text``) is read as that
  item's recording. A clock time can be mistaken for a file time here, so a
  seek past the end of the recording is refused rather than taken.

Media are linked by relative path, never embedded: a body-camera video runs
to gigabytes. The page plays them only where the files sit beside it.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

TEXT_SUFFIXES = {".txt", ".md", ".vtt", ".srt"}
CUE_SUFFIXES = (".vtt", ".srt")
VIDEO_SUFFIXES = {".mp4", ".m4v", ".webm", ".mov", ".ogv"}
AUDIO_SUFFIXES = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus",
                  ".flac"}
MEDIA_SUFFIXES = VIDEO_SUFFIXES | AUDIO_SUFFIXES

# One timestamp: 0:04:10, 04:10, 1:02:03.5, 00:29.9, 00:00:30,000 (SRT).
_TS = r"(?:\d{1,2}:)?\d{1,2}:\d{2}(?:[.,]\d+)?"
_TS_RE = re.compile(rf"(?<![\d:]){_TS}(?![\d:])")
_ITEM_TAG = r"R\d+"

# Timestamped-text line layouts, most specific first. Each yields the file
# time (the position in the recording), never the on-screen clock.
_LINE_PATTERNS = [
    # "14:02:10  R76  0:00:00  text": clock, record item, file time.
    re.compile(rf"^\s*{_TS}\s+(?P<item>{_ITEM_TAG})\s+(?P<t>{_TS})\s+"
               r"(?P<text>.*)$"),
    # "14:05:33.0 (file 4:25.0)  text": clock, then the file time named.
    re.compile(rf"^\s*{_TS}\s*\(file\s+(?P<t>{_TS})\)\s*(?P<text>.*)$"),
    # "[00:29.9] text" or "[0:00:30 --> 0:00:33] text".
    re.compile(rf"^\s*\[(?P<t>{_TS})(?:\s*(?:-->|-)\s*{_TS})?\]\s*"
               r"(?P<text>.*)$"),
    # "0:00:30  14:02:03  text": file time first, optional second column.
    re.compile(rf"^\s*(?P<t>{_TS})(?:\s+{_TS})?\s+(?P<text>\S.*)$"),
]
_CUE_TIMING = re.compile(rf"^\s*(?P<a>{_TS})\s*-->\s*(?P<b>{_TS})")
_ITEM_IN_NAME = re.compile(r"(?<![A-Za-z0-9])R(\d+)(?!\d)")


def parse_seconds(ts: str) -> float | None:
    """'0:04:10' -> 250.0; '04:10' -> 250.0; '00:00:30,500' -> 30.5."""
    parts = ts.replace(",", ".").split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def source_time(src: dict) -> float | None:
    """The cited position in a recording, in seconds, or None.

    ``time`` wins; otherwise the timestamp in ``raw`` ("R76 at 0:04:10"). When
    ``raw`` names both a clock and a file time, the one marked "file" is it.
    """
    t = src.get("time")
    if isinstance(t, (int, float)) and t >= 0:
        return float(t)
    for text in (t if isinstance(t, str) else "", src.get("raw") or ""):
        m = re.search(rf"file(?:\s+time)?\s*({_TS})", text)
        if m:
            return parse_seconds(m.group(1))
        m = _TS_RE.search(text)
        if m:
            return parse_seconds(m.group(0))
    return None


def source_item(src: dict) -> str | None:
    """'R76' from a source ref's item (or raw), else None."""
    for text in (src.get("item") or "", src.get("raw") or ""):
        m = re.match(r"\s*R\.?\s*(\d+)\b", str(text))
        if m:
            return f"R{m.group(1)}"
    return None


def is_pdf(p: Path) -> bool:
    """True when the file's bytes are a PDF (the header may follow junk)."""
    try:
        with open(p, "rb") as fh:
            return b"%PDF" in fh.read(1024)
    except OSError:
        return False


def source_kind(p: Path) -> str | None:
    """'pdf', 'transcript', or 'media' — or None for anything else."""
    suf = p.suffix.lower()
    if is_pdf(p):
        return "pdf"
    if suf in TEXT_SUFFIXES:
        return "transcript"
    if suf in MEDIA_SUFFIXES:
        return "media"
    return None


def sibling_pdf(p: Path) -> Path | None:
    """The PDF a text file was extracted from (pdf_text_sidecars writes
    ``R74 - Order.txt`` beside ``R74 - Order.pdf``)."""
    for cand in (p.with_suffix(".pdf"), p.with_suffix(".ocr.pdf")):
        if cand.exists() and is_pdf(cand):
            return cand
    return None


def sibling_media(p: Path) -> Path | None:
    """The recording a transcript is named for (same stem, same folder)."""
    for suf in sorted(MEDIA_SUFFIXES):
        for cand in (p.with_suffix(suf), p.with_suffix(suf.upper())):
            if cand.exists():
                return cand
    return None


def sibling_transcript(media: Path) -> Path | None:
    """A transcript named for a recording: .vtt, then .srt, then .txt."""
    for suf in (*CUE_SUFFIXES, ".txt"):
        cand = media.with_suffix(suf)
        if cand.exists():
            return cand
    return None


def _item_globs(n: str) -> list[str]:
    # A literal boundary after the number keeps R7 from matching R75.
    return [f"R{n} - *", f"R{n}-*", f"R{n}_*", f"R{n}.*"]


def find_media(n: str, dirs) -> Path | None:
    """The recording for record item R<n> in the first dir that has one."""
    for d in dirs:
        if not d or not Path(d).is_dir():
            continue
        for pat in _item_globs(n):
            for cand in sorted(Path(d).glob(pat)):
                if cand.suffix.lower() in MEDIA_SUFFIXES:
                    return cand
    return None


def find_cue_transcript(n: str, dirs) -> Path | None:
    """A .vtt/.srt named for record item R<n> with no recording beside it."""
    for d in dirs:
        if not d or not Path(d).is_dir():
            continue
        for pat in _item_globs(n):
            for cand in sorted(Path(d).glob(pat)):
                if cand.suffix.lower() in CUE_SUFFIXES:
                    return cand
    return None


def read_text(p: Path) -> str:
    """Transcript text: UTF-8 (BOM tolerated), else cp1252 from Windows."""
    data = p.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _clean_cue_text(s: str) -> str:
    s = re.sub(r"<v(?:\.[^ >]*)?\s+([^>]*)>", r"\1: ", s)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).strip()


def parse_cues(text: str) -> list[dict]:
    """WebVTT or SRT -> rows. NOTE blocks become untimed rows in place."""
    rows: list[dict] = []
    blocks = re.split(r"\r?\n[ \t]*\r?\n", text.strip())
    for i, block in enumerate(blocks):
        lines = block.splitlines()
        if not lines:
            continue
        if i == 0 and lines[0].startswith("WEBVTT"):
            continue
        if lines[0].startswith("NOTE"):
            note = [lines[0][4:].strip()] + lines[1:]
            rows.extend({"t": None, "item": None, "text": ln}
                        for ln in note if ln.strip())
            continue
        if lines[0].startswith(("STYLE", "REGION")):
            continue
        for j, ln in enumerate(lines):
            m = _CUE_TIMING.match(ln)
            if m:
                body = " ".join(x.strip() for x in lines[j + 1:] if x.strip())
                rows.append({"t": parse_seconds(m.group("a")),
                             "e": parse_seconds(m.group("b")),
                             "item": None, "text": _clean_cue_text(body)})
                break
    return rows


def parse_text_lines(text: str) -> list[dict]:
    """Timestamped text -> rows, one per line; untimed lines kept as-is."""
    rows: list[dict] = []
    for ln in text.splitlines():
        ln = ln.rstrip()
        row = {"t": None, "item": None, "text": ln}
        for pat in _LINE_PATTERNS:
            m = pat.match(ln)
            if m:
                row = {"t": parse_seconds(m.group("t")),
                       "item": (m.groupdict().get("item") or None),
                       "text": m.group("text").strip()}
                break
        rows.append(row)
    return rows


def parse_transcript(p: Path) -> list[dict]:
    text = read_text(p)
    if p.suffix.lower() in CUE_SUFFIXES or text.lstrip().startswith("WEBVTT"):
        return parse_cues(text)
    return parse_text_lines(text)


def _media_url(media: Path, viewer_dir: Path) -> str:
    try:
        rel = os.path.relpath(media.resolve(), viewer_dir.resolve())
    except ValueError:  # different drive (Windows)
        return media.resolve().as_uri()
    return quote(rel.replace(os.sep, "/"), safe="/")


def _safe_name(stem: str, taken: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("_") or "transcript"
    name, n = base[:60], 1
    while name in taken:
        n += 1
        name = f"{base[:56]}_{n}"
    taken.add(name)
    return name


def media_map(path: Path, rows: list[dict], items: set[str],
              search_dirs) -> tuple[dict[str, Path], str | None]:
    """Recordings a transcript can play: {item or '': media path}, default.

    Items come from the rows' item column, the source refs that cite the
    transcript, and the transcript's own filename (R75-R76_...).
    """
    found: dict[str, Path] = {}
    default = None
    if path.suffix.lower() in MEDIA_SUFFIXES:
        m = _ITEM_IN_NAME.search(path.stem)
        key = f"R{m.group(1)}" if m else ""
        found[key] = path
        default = key
    else:
        sib = sibling_media(path)
        if sib:
            m = _ITEM_IN_NAME.search(sib.stem)
            key = f"R{m.group(1)}" if m else ""
            found[key] = sib
            default = key
    want = set(items)
    want |= {r["item"] for r in rows if r.get("item")}
    want |= {f"R{n}" for n in _ITEM_IN_NAME.findall(path.stem)}
    dirs = [*search_dirs, path.parent]
    for it in sorted(want, key=lambda s: int(s[1:])):
        if it in found:
            continue
        hit = find_media(it[1:], dirs)
        if hit:
            found[it] = hit
            default = default or it
    return found, default


def generate_av_viewers(entries: dict[str, set[str]], output_path: Path,
                        search_dirs=()) -> dict[str, str]:
    """Write one viewer per transcript (or bare recording) into the page's
    sidecar dir. ``entries`` maps an absolute path to the record items whose
    source refs cite it. Returns {absolute path: viewer URL relative to the
    page}. Media are linked, never embedded; identical viewers are pooled."""
    out: dict[str, str] = {}
    if not entries:
        return out
    viewer_dir = output_path.parent / (output_path.stem + "_pdfs")
    taken: set[str] = set()
    by_hash: dict[str, str] = {}
    linked_media: set[Path] = set()
    for key in sorted(entries):
        p = Path(key)
        try:
            rows = ([] if p.suffix.lower() in MEDIA_SUFFIXES
                    else parse_transcript(p))
        except OSError as e:
            print(f"  Warning: could not read {p}: {e}", file=sys.stderr)
            continue
        found, default = media_map(p, rows, entries[key], search_dirs)
        media = {k: {"url": _media_url(v, viewer_dir), "name": v.name,
                     "kind": ("video" if v.suffix.lower() in VIDEO_SUFFIXES
                              else "audio")}
                 for k, v in found.items()}
        linked_media.update(found.values())
        data = {"title": p.name, "rows": rows, "media": media,
                "default": default,
                "machine": bool(re.search(r"machine", p.name, re.I))}
        payload = json.dumps(data, ensure_ascii=True,
                             separators=(",", ":")).replace("</", "<\\/")
        digest = hashlib.sha256(payload.encode("ascii")).hexdigest()
        if digest in by_hash:
            out[key] = by_hash[digest]
            continue
        viewer_dir.mkdir(exist_ok=True)
        vf = viewer_dir / (_safe_name(p.stem, taken) + ".html")
        vf.write_text(viewer_html(payload, p.name), encoding="utf-8")
        out[key] = by_hash[digest] = vf.relative_to(
            output_path.parent).as_posix()
        if not found and p.suffix.lower() not in MEDIA_SUFFIXES:
            items = ", ".join(sorted(entries[key])) or "none named"
            print(f"  Note: no recording found for transcript {p.name} "
                  f"(items: {items}); it shows as text only.",
                  file=sys.stderr)
    if out:
        n_t = sum(1 for k in out if Path(k).suffix.lower() in TEXT_SUFFIXES)
        print(f"  Transcript/media viewers: {len(set(out.values()))} "
              f"({n_t} transcript source(s), {len(linked_media)} recording(s) "
              "linked by relative path, not embedded or bundled)",
              file=sys.stderr)
    return out


def av_source_hash(src: dict) -> str:
    """Viewer hash for a transcript/media source: #hl=quote&t=sec&item=R76."""
    parts = []
    qt = (src.get("quote") or "").strip()
    if qt:
        parts.append("hl=" + quote(qt[:200]))
    t = source_time(src)
    if t is not None:
        parts.append(f"t={t:g}")
    it = source_item(src)
    if it:
        parts.append("item=" + it)
    return ("#" + "&".join(parts)) if parts else ""


def viewer_html(payload: str, title: str) -> str:
    return (_VIEWER_TEMPLATE
            .replace("__TITLE__", html.escape(title))
            .replace("__DATA__", payload))


_VIEWER_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>__TITLE__</title>
<style>
html, body { margin: 0; height: 100%; }
body { display: flex; flex-direction: column; background: #fff; color: #1a1a1a;
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
#top { flex: none; background: #f2f2ef; border-bottom: 1px solid #c9c9c5;
  padding: 6px 10px; }
#bar { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center;
  font-size: 12px; color: #444; }
#bar .name { font-weight: 600; color: #1a1a1a; }
#bar .warn { color: #7a4a00; background: #fff1d6; border: 1px solid #e0b866;
  border-radius: 3px; padding: 0 5px; }
#tabs button { font: inherit; font-size: 12px; padding: 1px 8px;
  border: 1px solid #9ab8dc; background: #fff; border-radius: 3px;
  cursor: pointer; }
#tabs button.on { background: #1a4d8a; color: #fff; border-color: #1a4d8a; }
#player { margin-top: 6px; }
#player video { display: block; max-width: 100%; max-height: 40vh;
  background: #000; }
#player audio { width: 100%; }
#msg { font-size: 12px; color: #555; margin-top: 4px; }
#rows { flex: 1; overflow: auto; padding: 6px 0 40vh;
  font: 13px/1.5 ui-monospace, Menlo, Consolas, monospace; }
.row { display: flex; gap: 10px; padding: 1px 10px; white-space: pre-wrap; }
.row.plain { color: #555; }
.row.t { cursor: pointer; }
.row.t:hover { background: #eef3fa; }
.ts { flex: none; color: #1a4d8a; min-width: 7.5ch; text-align: right; }
.it { flex: none; color: #666; min-width: 3.5ch; }
.tx { flex: 1; }
.row.now { background: #fff3c4; box-shadow: inset 3px 0 #b8860b; }
.row.hit { background: #dde8f5; box-shadow: inset 3px 0 #1a4d8a; }
mark { background: #ffd54a; color: inherit; padding: 0 1px; }
</style>
</head>
<body>
<div id="top">
  <div id="bar"><span class="name" id="name"></span><span id="tabs"></span>
    <label><input type="checkbox" id="follow"> follow playback</label></div>
  <div id="player"></div>
  <div id="msg"></div>
</div>
<div id="rows"></div>
<script>
var DATA = __DATA__;
var hp = new URLSearchParams(location.hash.slice(1));
var HL = hp.get('hl') || '';
var T0 = hp.has('t') ? parseFloat(hp.get('t')) : NaN;
var ITEM0 = hp.get('item') || '';
var rows = DATA.rows || [];
var media = DATA.media || {};
var keys = Object.keys(media);
var multi = rows.some(function (r) { return r.item; });
var cur = null, el = null, pending = null, nowRow = -1;
var rowEls = [];

function fmt(t) {
  var h = Math.floor(t / 3600), m = Math.floor(t % 3600 / 60),
      s = Math.floor(t % 60);
  return (h ? h + ':' + (m < 10 ? '0' : '') : '') + m + ':' +
         (s < 10 ? '0' : '') + s;
}
function msg(s) { document.getElementById('msg').textContent = s || ''; }

document.getElementById('name').textContent = DATA.title;
var bar = document.getElementById('bar');
var warn = document.createElement('span');
warn.className = 'warn';
warn.textContent = DATA.machine
  ? 'Machine transcript \\u2014 not official; check by ear'
  : 'Transcript \\u2014 no PDF behind this source';
bar.insertBefore(warn, bar.children[1]);

// --- player -----------------------------------------------------------
function load(k) {
  if (!media[k]) return false;
  if (cur === k && el) return true;
  cur = k;
  var box = document.getElementById('player');
  box.innerHTML = '';
  el = document.createElement(media[k].kind);
  el.controls = true;
  el.preload = 'metadata';
  el.src = media[k].url;
  el.addEventListener('error', function () {
    msg('Could not load the recording ' + media[k].name + ' (' +
        media[k].url + '). It is linked, not embedded: keep this page ' +
        'beside the record folder. The transcript is still usable.');
  });
  el.addEventListener('loadedmetadata', function () {
    if (pending !== null) { var p = pending; pending = null; seek(p, false); }
  });
  el.addEventListener('timeupdate', track);
  box.appendChild(el);
  document.querySelectorAll('#tabs button').forEach(function (b) {
    b.classList.toggle('on', b.getAttribute('data-k') === k);
  });
  return true;
}
function seek(t, play) {
  if (!el || isNaN(t)) return;
  if (el.readyState < 1) { pending = t; return; }
  if (isFinite(el.duration) && t > el.duration + 1) {
    msg('The time ' + fmt(t) + ' is past the end of this recording (' +
        fmt(el.duration) + '); it may be a clock time, not a file time.');
    return;
  }
  msg('');
  el.currentTime = Math.max(0, t - 1);
  if (play) { var pr = el.play(); if (pr && pr.catch) pr.catch(function () {}); }
}
function track() {
  if (!el) return;
  var t = el.currentTime, best = -1;
  for (var i = 0; i < rows.length; i++) {
    var r = rows[i];
    if (r.t === null || r.t === undefined) continue;
    if (r.item && cur && r.item !== cur) continue;
    if (r.t <= t + 0.25) best = i; else if (!multi) break;
  }
  if (best === nowRow) return;
  if (nowRow >= 0) rowEls[nowRow].classList.remove('now');
  nowRow = best;
  if (best >= 0) {
    rowEls[best].classList.add('now');
    if (document.getElementById('follow').checked)
      rowEls[best].scrollIntoView({block: 'center'});
  }
}

var tabs = document.getElementById('tabs');
if (keys.length > 1) {
  keys.forEach(function (k) {
    var b = document.createElement('button');
    b.textContent = k || media[k].name;
    b.title = media[k].name;
    b.setAttribute('data-k', k);
    b.onclick = function () { load(k); };
    tabs.appendChild(b);
  });
}
if (!keys.length) {
  document.getElementById('follow').parentNode.style.display = 'none';
  msg('No recording was found for this transcript, so it shows as text only.');
}

// --- transcript -------------------------------------------------------
var box = document.getElementById('rows');
rows.forEach(function (r, i) {
  var d = document.createElement('div');
  var timed = r.t !== null && r.t !== undefined;
  d.className = 'row ' + (timed ? 't' : 'plain');
  if (timed) {
    var ts = document.createElement('span');
    ts.className = 'ts'; ts.textContent = fmt(r.t);
    d.appendChild(ts);
    if (multi) {
      var it = document.createElement('span');
      it.className = 'it'; it.textContent = r.item || '';
      d.appendChild(it);
    }
    d.title = 'Play from ' + fmt(r.t);
    d.onclick = function () {
      if (window.getSelection && String(window.getSelection())) return;
      var k = (r.item && media[r.item]) ? r.item
            : (cur !== null ? cur : DATA.default);
      if (load(k)) seek(r.t, true);
    };
  }
  var tx = document.createElement('span');
  tx.className = 'tx'; tx.textContent = r.text;
  d.appendChild(tx);
  box.appendChild(d);
  rowEls.push(d);
});

// --- find the cited passage ------------------------------------------
// Machine transcripts and ledger quotes rarely agree on case, punctuation,
// or line breaks, so both sides fold to lowercase letters and digits with
// single spaces; apostrophes drop ("I'm" == "Im"). The map leads each
// folded character back to its row and offset.
function fold(s, map, row) {
  var out = '', sp = true;
  for (var i = 0; i < s.length; i++) {
    var c = s[i].toLowerCase();
    if (c === "'" || c === '\\u2019' || c === '\\u2018') continue;
    if (/[\\p{L}\\p{N}]/u.test(c)) {
      out += c; sp = false;
      if (map) map.push([row, i]);
    } else if (!sp) {
      out += ' '; sp = true;
      if (map) map.push([row, i]);
    }
  }
  return out;
}
function locate(q) {
  var map = [], hay = '';
  rows.forEach(function (r, i) {
    hay += fold(r.text, map, i);
    if (!/ $/.test(hay)) { hay += ' '; map.push([i, r.text.length]); }
  });
  var needle = fold(q).trim();
  if (!needle) return null;
  var tries = [needle];
  var w = needle.split(' ');
  if (w.length > 8) {
    tries.push(w.slice(0, 8).join(' '), w.slice(-8).join(' '));
  }
  for (var k = 0; k < tries.length; k++) {
    var at = hay.indexOf(tries[k]);
    if (at >= 0) {
      var end = at + tries[k].length - 1;
      return {a: map[at], b: map[end], partial: k > 0};
    }
  }
  return null;
}
function mark(i, from, to) {
  var tx = rowEls[i].querySelector('.tx');
  var s = rows[i].text;
  tx.textContent = '';
  tx.appendChild(document.createTextNode(s.slice(0, from)));
  var m = document.createElement('mark');
  m.textContent = s.slice(from, to);
  tx.appendChild(m);
  tx.appendChild(document.createTextNode(s.slice(to)));
  rowEls[i].classList.add('hit');
}

var startT = T0, startItem = ITEM0, hit = null;
if (HL) {
  hit = locate(HL);
  if (hit) {
    var ra = hit.a[0], rb = hit.b[0];
    for (var i = ra; i <= rb; i++) {
      mark(i, i === ra ? hit.a[1] : 0,
           i === rb ? hit.b[1] + 1 : rows[i].text.length);
    }
    rowEls[ra].scrollIntoView({block: 'center'});
    for (var j = ra; j >= 0; j--) {
      if (rows[j].t !== null && rows[j].t !== undefined) {
        startT = rows[j].t;
        if (rows[j].item) startItem = rows[j].item;
        break;
      }
    }
    if (hit.partial) msg('Only part of the cited quote was found; ' +
                         'the match shown is approximate.');
  } else {
    msg('The cited quote was not found in this transcript' +
        (isNaN(T0) ? '.' : '; cued to the cited time instead.'));
  }
}
if (!hit && !isNaN(T0)) {
  // No passage to anchor on: show the line nearest the cited time.
  var near = -1;
  rows.forEach(function (r, i) {
    if (r.t === null || r.t === undefined) return;
    if (ITEM0 && r.item && r.item !== ITEM0) return;
    if (r.t <= T0) near = i;
  });
  if (near >= 0) {
    rowEls[near].classList.add('hit');
    rowEls[near].scrollIntoView({block: 'center'});
  }
}
var first = (startItem && media[startItem]) ? startItem
          : (DATA.default !== null && media[DATA.default] ? DATA.default
          : keys[0]);
if (first !== undefined && load(first) && !isNaN(startT)) seek(startT, false);
</script>
</body>
</html>
"""
