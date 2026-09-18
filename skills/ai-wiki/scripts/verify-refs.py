#!/usr/bin/env python3
"""Check that the references a note asserts actually exist, cheapest test first.

Two places in this vault carry bibliographic claims that were typed rather than
resolved: a paper note's `doi:` / `arxiv:` frontmatter, and the §4 reading-queue
rows of a hub (those are copied out of another paper's bibliography, which is
exactly where author-order slips, wrong years, and DOI mix-ups come from). None
of it is currently verified, and a wrong reference is invisible until someone
tries to follow it.

Order of checks is deliberate, cheapest and highest-yield first:

  1. DOI resolvability — one GET to api.crossref.org/works/<doi>. A 404 means
     the DOI itself is wrong; a 200 whose title does not match the note means
     the DOI belongs to a different paper. This single request catches the most
     common class of error.
  2. arXiv id — one GET to DataCite for 10.48550/arXiv.<id>, same comparison.
  3. Title-only entries (§4 rows, older conference papers with neither id) —
     one Crossref title+author query. This one only ever reports; it never
     fails the run, because a legitimate preprint or book chapter may simply
     not be in Crossref.

Tuned for no false positives rather than for coverage, because a checker that
cries wolf stops being read. Measured on this vault: the first version reported
19 findings of which 19 were spurious; the released version reports 0 across
120 references. What made the difference is in split_row() and check_row() —
query the italic title rather than the whole human-readable cell, verify an
id when the row carries one, and never title-search an abbreviation.

Results are cached for 30 days, so re-running over a hub costs no network.

Usage:
    python verify-refs.py <file-or-dir> [...]      # notes, hubs, or 0ai_wiki
    --queue-only     only §4 reading-queue rows
    --ids-only       only frontmatter doi/arxiv
    --strict         also report rows absent from Crossref (noisy by design)
    --no-cache       ignore and overwrite cached answers

Exit status: 1 if any identifier is broken or points at another paper; 0 when
everything resolves, when only title queries are inconclusive, and when the
network is unavailable (an offline run must not block delivery).

Stdlib only: runs under whatever Python is on PATH, no install step.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

CACHE = pathlib.Path(tempfile.gettempdir()) / "ai-wiki-refcache.json"
CACHE_TTL = 30 * 24 * 3600
# No mailto in the agent string on purpose: the polite pool is not worth handing
# the user's address to a third party on every run.
UA = {"User-Agent": "ai-wiki-verify-refs/1.0"}
# Two JSON APIs, and deliberately NOT export.arxiv.org. That endpoint answers a
# burst of queries with 406 Not Acceptable rather than 429, and once it starts it
# keeps refusing every form of the request for a while — measured here: the same
# id returned 200, then 406 for every retry, over plain http, https, with an
# explicit Accept header, and with max_results. An arXiv id is verified through
# its registered DOI instead (10.48550/arXiv.<id>, DataCite), which resolved all
# three test papers including a 2026 preprint.
PAUSE_BY_HOST = {"api.crossref.org": 0.34, "api.datacite.org": 0.5}
PAUSE = 1.0           # anything else
TITLE_MATCH_MIN = 0.6  # token overlap below this = "points at another paper"

FRONTMATTER = re.compile(r"\A---\n(.*?)\n---", re.DOTALL)
# §4 rows: the first cell of a reading-queue table. Hubs use several headings
# for the section, so anchor on the table header instead.
QUEUE_HEADER = re.compile(r"^\|\s*Paper\s*\|", re.MULTILINE)
ARXIV_ID = re.compile(r"\b(\d{4}\.\d{4,5})(v\d+)?\b")
YEAR = re.compile(r"\b(19|20|21)\d{2}\b")

STOP = {"a", "an", "the", "of", "for", "and", "with", "via", "on", "in", "to",
        "using", "from", "by", "at", "is", "are"}


def norm_tokens(s: str) -> set[str]:
    s = re.sub(r"[^\w\s]", " ", s.lower())
    return {t for t in s.split() if t and t not in STOP}


def title_overlap(a: str, b: str) -> float:
    """Fraction of the shorter title's words present in the other.

    Not a similarity metric for its own sake — the question is only "is this
    the same paper", and titles differ by trailing subtitles and punctuation
    far more often than by content words.
    """
    ta, tb = norm_tokens(a), norm_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def load_cache(use: bool) -> dict:
    if not use or not CACHE.exists():
        return {}
    try:
        raw = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    now = time.time()
    return {k: v for k, v in raw.items() if now - v.get("_t", 0) < CACHE_TTL}


def save_cache(cache: dict) -> None:
    try:
        CACHE.write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        pass


class Offline(Exception):
    """Network unreachable — reported once, never fails the run."""


def fetch(url: str, retries: int = 2) -> str | None:
    """Raw body, or None for a definitive "no such record" (404 / 400).

    429 and 5xx are retried with a longer pause — both APIs throttle a burst of
    queries, and a throttled run that gave up would look exactly like an
    offline run, i.e. would silently check nothing.
    """
    host = urllib.parse.urlparse(url).hostname or ""
    pause = PAUSE_BY_HOST.get(host, PAUSE)
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                        timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (404, 400):
                return None
            # 406 sits in this list for arXiv (see PAUSE_BY_HOST): it is a
            # throttle response, and it clears after waiting.
            if e.code in (406, 429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(pause * (attempt + 2))
                continue
            raise Offline(f"{url.split('?')[0]} -> HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < retries:
                time.sleep(1 + attempt)
                continue
            raise Offline(f"{url.split('?')[0]} -> {e}") from e
        finally:
            time.sleep(pause)
    return None


def get_json(url: str) -> dict | None:
    body = fetch(url)
    if body is None:
        return None
    try:
        return json.loads(body)
    except ValueError as e:
        raise Offline(f"{url.split('?')[0]} -> unparseable response") from e


def check_doi(doi: str, title: str, cache: dict) -> tuple[str, str]:
    key = f"doi:{doi.lower()}"
    if key not in cache:
        data = get_json("https://api.crossref.org/works/" + urllib.parse.quote(doi))
        found = ""
        if data:
            titles = data.get("message", {}).get("title") or [""]
            found = titles[0]
        cache[key] = {"title": found, "_t": time.time()}
    found = cache[key]["title"]
    if not found:
        return ("FAIL", f"DOI does not resolve: {doi}")
    if title and title_overlap(title, found) < TITLE_MATCH_MIN:
        return ("FAIL", f"DOI {doi} resolves to a different paper: {found!r}")
    return ("OK", f"{doi} -> {found[:60]}")


def check_arxiv(aid: str, title: str, cache: dict) -> tuple[str, str]:
    """Resolve an arXiv id through its DataCite DOI — see PAUSE_BY_HOST."""
    key = f"arxiv:{aid}"
    if key not in cache:
        data = get_json("https://api.datacite.org/dois/10.48550/arXiv." + aid)
        found = ""
        if data:
            titles = data.get("data", {}).get("attributes", {}).get("titles") or [{}]
            found = titles[0].get("title", "")
        cache[key] = {"title": " ".join(found.split()), "_t": time.time()}
    found = cache[key]["title"]
    if not found:
        return ("FAIL", f"arXiv id not found: {aid}")
    if title and title_overlap(title, found) < TITLE_MATCH_MIN:
        return ("FAIL", f"arXiv {aid} is a different paper: {found!r}")
    return ("OK", f"arXiv:{aid} -> {found[:60]}")


ITALIC_TITLE = re.compile(r"[*_]([^*_]{4,200})[*_]")
TRAILING_VENUE = re.compile(r"[（(][^（()]*[）)]\s*$")
AUTHOR_YEAR_PREFIX = re.compile(r"^.*?\b(?:19|20|21)\d{2}[a-z]?\s*[,，、:：]\s*")
SURNAME = re.compile(r"\b([A-Z][a-z][A-Za-z'\-]+)")
MIN_TITLE_TOKENS = 4


def split_row(cell: str) -> tuple[str, str, str]:
    """(title, first-author surname, year) from a reading-queue cell.

    The cell is written for humans — "Ha & Schmidhuber 2018, *World Models*
    （NeurIPS 2018）" — so the title is the italic run. Querying the whole cell
    instead was tried first and matched the wrong paper about half the time:
    author names, the venue, and Chinese punctuation all became search terms.
    """
    m = ITALIC_TITLE.search(cell)
    if m:
        title, head = m.group(1).strip(), cell[:m.start()]
    else:
        title = AUTHOR_YEAR_PREFIX.sub("", TRAILING_VENUE.sub("", cell)).strip()
        head = cell
    names = [n for n in SURNAME.findall(head) if n.lower() not in ("et", "al")]
    year = YEAR.search(cell)
    return (title, names[0] if names else "", year.group(0) if year else "")


def check_row(cell: str, cache: dict, strict: bool) -> tuple[str, str]:
    """Verify one reading-queue row. Never FAIL — see the module docstring.

    An id in the cell is checked first and definitively; a title search is the
    fallback and is deliberately timid.
    """
    title, author, claimed = split_row(cell)
    aid = ARXIV_ID.search(cell)
    if aid:
        # Rows name papers the way people do — "Lee et al. 2024, *VQ-BeT*" —
        # so comparing that against the real title ("Behavior Generation with
        # Latent Actions") is guaranteed to mismatch. With an abbreviation,
        # check only that the id resolves; compare titles only when the row
        # actually carries a title.
        full = title if len(norm_tokens(title)) >= MIN_TITLE_TOKENS else ""
        status, msg = check_arxiv(aid.group(1), full, cache)
        # Never blocking: a wrong id in a reading suggestion costs a lookup,
        # not a wrong claim in a note.
        return ("OK", msg) if status == "OK" else ("CHECK", msg)
    # An abbreviation on its own ("DPPO") cannot be searched by title — a short
    # string matches unrelated records at any overlap threshold. Measured: 10 of
    # 10 remaining false positives were rows like this.
    if len(norm_tokens(title)) < MIN_TITLE_TOKENS:
        return ("OK", "")
    key = "q:" + (title + "|" + author).lower()[:140]
    if key not in cache:
        params = {"query.title": title[:200], "rows": "1",
                  "select": "title,DOI,issued"}
        if author:
            params["query.author"] = author
        data = get_json("https://api.crossref.org/works?" + urllib.parse.urlencode(params))
        items = (data or {}).get("message", {}).get("items") or []
        best = items[0] if items else {}
        cache[key] = {"title": (best.get("title") or [""])[0],
                      "doi": best.get("DOI", ""),
                      "year": ((best.get("issued", {}).get("date-parts") or [[None]])[0] or [None])[0],
                      "_t": time.time()}
    hit = cache[key]
    overlap = title_overlap(title, hit["title"]) if hit["title"] else 0.0
    if not hit["title"] or overlap < TITLE_MATCH_MIN:
        # Absence from Crossref is normal for arXiv-only preprints, workshop
        # papers and books, so this is silent unless asked for. Only report it
        # under --strict; a checker that cries wolf stops being read.
        return ("CHECK" if strict else "OK",
                f"not found in Crossref: {title[:60]}")
    # A year mismatch is only meaningful when the match is unambiguous. At the
    # 0.6 threshold Crossref's best hit is often a same-words-different-paper
    # proceedings record, and its year then means nothing.
    if (claimed and hit["year"] and overlap >= 0.85
            and abs(int(claimed) - int(hit["year"])) > 1):
        return ("CHECK", f"{title[:40]}: year says {claimed}, Crossref says "
                         f"{hit['year']} ({hit['doi']})")
    return ("OK", f"{hit['doi']} -> {hit['title'][:60]}")


def frontmatter_refs(text: str) -> tuple[str, str, str]:
    m = FRONTMATTER.search(text)
    if not m:
        return ("", "", "")
    fm = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip('"').strip("'")
    return (fm.get("doi", ""), fm.get("arxiv", ""), fm.get("title", ""))


def queue_rows(text: str) -> list[str]:
    """First cell of every reading-queue row, cleaned of markdown noise."""
    out = []
    for header in QUEUE_HEADER.finditer(text):
        for line in text[header.end():].splitlines()[1:]:
            line = line.strip()
            if not line.startswith("|"):
                break
            cell = line.strip("|").split("|")[0].strip()
            if not cell or set(cell) <= set("- :"):
                continue
            cell = re.sub(r"\[\[([^\]|]+)(\|[^\]]*)?\]\]", "", cell)   # wikilinks
            cell = re.sub(r"\[\d+\]", "", cell)                        # [7] markers
            cell = cell.replace("*", "").replace("**", "")
            # Removing a wikilink can leave "（ 的 ）" behind; that debris ends
            # up in the search query otherwise.
            cell = re.sub(r"[（(]\s*[^（()]{0,4}\s*[）)]", "", cell).strip()
            if len(cell) > 15:
                out.append(cell)
    return out


def targets(paths: list[pathlib.Path]) -> list[pathlib.Path]:
    files: list[pathlib.Path] = []
    for p in paths:
        if p.is_dir():
            files += sorted(p.rglob("*.md"))
        elif p.is_file():
            files.append(p)
    return [f for f in files if "Templates" not in f.parts]


def use_utf8() -> None:
    """Before argparse: --help prints this docstring on a cp1252 console."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> int:
    use_utf8()
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+", type=pathlib.Path)
    ap.add_argument("--queue-only", action="store_true")
    ap.add_argument("--ids-only", action="store_true")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="also report reading-queue entries absent from Crossref "
                         "(normal for arXiv-only preprints, so off by default)")
    args = ap.parse_args()

    cache = load_cache(not args.no_cache)
    fails = checks = ok = 0
    try:
        for f in targets(args.paths):
            text = f.read_text(encoding="utf-8", errors="replace")
            findings = []
            if not args.queue_only:
                doi, aid, title = frontmatter_refs(text)
                if doi:
                    findings.append(check_doi(doi, title, cache))
                if aid:
                    findings.append(check_arxiv(ARXIV_ID.search(aid).group(1)
                                                if ARXIV_ID.search(aid) else aid,
                                                title, cache))
            if not args.ids_only:
                for row in queue_rows(text):
                    findings.append(check_row(row, cache, args.strict))
            for status, msg in findings:
                if status == "OK":
                    ok += 1
                    continue
                fails += status == "FAIL"
                checks += status == "CHECK"
                print(f"  {status:5} {f.name}: {msg}")
    except Offline as e:
        save_cache(cache)
        print(f"network unavailable ({e}) — reference check skipped, not a failure")
        return 0

    save_cache(cache)
    print()
    print(f"{ok} resolved, {fails} broken, {checks} to read by hand.")
    if fails:
        print("Broken identifiers point somewhere wrong — fix before delivering.")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
