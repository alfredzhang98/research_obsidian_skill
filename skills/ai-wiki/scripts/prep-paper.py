#!/usr/bin/env python3
"""Map an extracted paper before reading it, so the body can be read exactly.

`paper-search read` dumps the whole PDF as one flat text file, of which 17–41%
is the bibliography (measured over five papers: 822/1147, 569/890, 418/503,
432/626, 540/911 lines of body). Paging through that in fixed-size chunks means
guessing where the body ends, re-reading page furniture, and dragging the
reference list into context for nothing.

This prints the headings with line numbers — roughly 25 lines to read instead
of ~1000 — so the body can then be read as one or two exact ranges, and the
bibliography grepped rather than read.

It makes no judgement about content. It only says where things are.

Figure crops are NOT triaged here. That job moved into `paper-figures` itself,
which has the crop rect and every caption bbox in hand and can therefore decide
exactly rather than guess: it reports a crop that swallowed a neighbour, and any
figure the body names that was never extracted. A size-based guess was tried
here first and was measurably worse — the crops that had actually swallowed a
neighbour were only 1.65–1.68x the median height, and a truncated table was
0.96x, i.e. invisible. Read the `warnings` from that manifest instead.

Usage:
    python prep-paper.py <extracted-text>

Stdlib only: runs under whatever Python is on PATH, with no install step.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

# PDF text extraction letterspaces small caps: "R EFERENCES", "I NTRODUCTION".
# Undo that before matching, or every heading regex misses.
SMALLCAP = re.compile(r"\b([A-Z]) ([A-Z]{2,})")

# A heading is short, starts with a section marker (roman, arabic, or the word
# APPENDIX), and is mostly capitals. Keep it loose — a false positive costs one
# line of output, a false negative costs a blind read.
HEADING = re.compile(
    r"^\s*(?:"
    r"(?P<roman>[IVXL]{1,5})\.|"
    r"(?P<num>\d+(?:\.\d+)*)\.?|"
    r"(?P<app>APPENDIX(?:\s+[A-Z])?)|"
    r"(?P<appletter>[A-Z]\.\d+)"
    r")?\s*(?P<title>[A-Z][A-Z0-9 \-&/]{3,60})\s*$"
)

# Numbered headings in title case: "1. Introduction", "2.4. Putting V, M, and C
# Together". The all-caps test below misses these entirely, and they are the
# house style of ICML/NeurIPS/ICLR — i.e. roughly half of what gets read here.
# Numbered LIST items look almost identical ("1. Collect 10,000 rollouts from a
# random policy."), so two cheap discriminators keep them out: a trailing period,
# and length. A stray false positive costs one line of output; a miss costs a
# blind read of the whole paper.
TITLE_CASE_HEADING = re.compile(r"^\d+(?:\.\d+)*\.?\s+[A-Z][A-Za-z0-9 ,()\-&/:']*$")
TITLE_CASE_MAX_WORDS = 8

STOP_WORDS = ("REFERENCES", "BIBLIOGRAPHY", "参考文献")
APPENDIX_WORDS = ("APPENDIX", "SUPPLEMENTARY", "附录")

# Appendices are often lettered rather than named: "A F ULL ELBO DERIVATION",
# "B.1 HYPERPARAMETERS". Only applied after the bibliography, where a lone
# leading capital cannot be a body section number.
APPENDIX_SHAPE = re.compile(r"^(?:[A-Z]\.\d+\s|[A-Z]\s+[A-Z]{2,})")

# Some papers title-case it ("References"), which fails the all-caps test that
# every other heading passes. Matched separately rather than loosening that
# test, which would flood the map with ordinary sentences.
BARE_STOP = re.compile(r"^\s*(references|bibliography|参考文献)\s*$", re.IGNORECASE)


def normalise(line: str) -> str:
    """Undo letterspaced small caps — ONE pass, deliberately.

    Looping until stable also merges the appendix letter into its title
    ("A F ULL" → "A FULL" → "AFULL"), which hides where the appendix starts.
    One pass fixes every real small-cap run, since they are independent matches.
    """
    return SMALLCAP.sub(r"\1\2", line)


def find_headings(lines: list[str]) -> list[tuple[int, str]]:
    found = []
    for n, raw in enumerate(lines, 1):
        s = normalise(raw).strip()
        if BARE_STOP.match(s):
            found.append((n, s.upper()))
            continue
        if not (3 < len(s) <= 70):
            continue
        if (TITLE_CASE_HEADING.match(s) and not s.endswith(".")
                and len(s.split()) <= TITLE_CASE_MAX_WORDS):
            found.append((n, s))
            continue
        letters = [c for c in s if c.isalpha()]
        if not letters or sum(c.isupper() for c in letters) / len(letters) < 0.8:
            continue
        if HEADING.match(s):
            found.append((n, s))
    return found


def section_map(path: pathlib.Path) -> int:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    heads = find_headings(lines)

    refs_at = next((n for n, s in heads if any(w in s for w in STOP_WORDS)), None)
    app_at = next((n for n, s in heads if any(w in s for w in APPENDIX_WORDS)), None)
    if app_at is None and refs_at is not None:
        # Lettered appendix with no "APPENDIX" heading — only look past the
        # bibliography, so body section letters cannot be mistaken for one.
        app_at = next((n for n, s in heads
                       if n > refs_at and APPENDIX_SHAPE.match(s)), None)

    print(f"{path.name}: {total} lines")
    print()
    print("  line  section")
    print("  ----  " + "-" * 56)
    for n, s in heads:
        mark = ""
        if refs_at and n == refs_at:
            mark = "   <- bibliography starts"
        elif app_at and n == app_at:
            mark = "   <- appendix starts"
        print(f"  {n:>4}  {s[:56]}{mark}")

    print()
    body_end = min(x for x in (refs_at, app_at, total + 1) if x) - 1
    print("suggested reads:")
    print(f"  body       1-{body_end}   ({body_end} lines)")
    if app_at:
        app_end = (refs_at - 1) if (refs_at and refs_at > app_at) else total
        print(f"  appendix   {app_at}-{app_end}   "
              f"— skim only for limitations / hyperparameters / extra ablations")
    if refs_at:
        ref_end = (app_at - 1) if (app_at and app_at > refs_at) else total
        skipped = ref_end - refs_at + 1
        print(f"  references {refs_at}-{ref_end}   ({skipped} lines = "
              f"{round(100 * skipped / total)}% of the file) — DO NOT read in full; "
              f"grep it for the few refs §4 actually needs")
    if not heads:
        print("  (no headings detected — scanned PDF or unusual layout; read in chunks)")
        return 1
    return 0


def use_utf8() -> None:
    """Force UTF-8 on stdout/stderr, before argparse can print the docstring.

    `--help` renders this module's docstring; on a Windows cp1252 console that
    raises UnicodeEncodeError before anything useful happens. Has to be called
    at the top of main(), not after parse_args().
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    use_utf8()
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text", type=pathlib.Path,
                    help="the extracted paper text from `paper-search read`")
    args = ap.parse_args()

    if not args.text.is_file():
        print(f"not a file: {args.text}", file=sys.stderr)
        return 2
    return section_map(args.text)


if __name__ == "__main__":
    raise SystemExit(main())
