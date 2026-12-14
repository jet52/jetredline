#!/usr/bin/env python3
"""Regenerate fragmented_transcript.pdf (needs reportlab; the tests do not).

Three pages of synthetic text:

1. ordinary prose, one text object per line;
2. a court-reporter-style transcript page laid out the way an invisible OCR
   layer over a scanned transcript is: one text object per word, fixed-pitch
   type, wide gaps, a line-number column, ruled margins, boxes narrower than
   the printed word, slight baseline jitter. poppler's layout analysis turns
   this page into roughly one flow per word;
3. ordinary prose again.

Usage: make_fragmented_transcript.py OUT.pdf
"""

import sys

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

PROSE = [
    "This page is ordinary prose. Each line is drawn as a single text",
    "object, the way a word processor writes a born-digital document, so",
    "poppler groups the lines into one block and reads them in order. The",
    "reading-order check must leave this page exactly as pdftotext gives it.",
    "A second paragraph follows, to give the page more than a handful of",
    "words: the detector ignores pages too short to judge, such as a stamp",
    "or a signature block, whatever their layout looks like to poppler.",
]

TRANSCRIPT = [
    "THE WITNESS: Yes.",
    "COUNSEL: And you checked the north pasture fence on",
    "the morning of the ninth, before the cattle got",
    "out onto the county road? You walked the whole",
    "line, from the gate to the windbreak and back,",
    "before you left for town?",
    "THE WITNESS: I drove it in the pickup. I looked",
    "at the posts from the cab, and the wire was up",
    "everywhere I could see. I did not get out to",
    "check the clips on every post along the slough.",
    "COUNSEL: So you cannot tell us whether the wire",
    "by the slough was fastened that morning, or",
    "whether it had already come loose before you",
    "drove past. Is that fair?",
    "THE WITNESS: That is fair. I could not see it from there.",
]


def prose_page(c, heading):
    c.setFont("Times-Roman", 12)
    y = 720
    c.drawString(72, y, heading)
    for line in PROSE:
        y -= 16
        c.drawString(72, y, line)
    c.showPage()


def transcript_page(c):
    y = 735
    for n, line in enumerate(TRANSCRIPT, 1):
        c.setFont("Courier", 10)
        c.drawRightString(80, y, str(n))
        speaker = line.startswith(("THE WITNESS:", "COUNSEL:"))
        x = 180 if speaker else 145
        for word in line.split():
            t = c.beginText(x, y + (n % 3) * 0.4)
            t.setFont("Courier", 10)
            t.setHorizScale(85)
            t.textOut(word)
            c.drawText(t)
            x += len(word) * 6.0 + 14
        y -= 27
    c.line(100, 60, 100, 760)
    c.line(103, 60, 103, 760)
    c.line(570, 60, 570, 760)
    c.showPage()


def main(out):
    c = canvas.Canvas(out, pagesize=letter, invariant=1)
    prose_page(c, "Page one.")
    transcript_page(c)
    prose_page(c, "Page three.")
    c.save()


if __name__ == "__main__":
    main(sys.argv[1])
