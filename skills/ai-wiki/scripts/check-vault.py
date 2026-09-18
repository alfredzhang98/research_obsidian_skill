#!/usr/bin/env python3
"""Run every deterministic pre-delivery check for the ai-wiki flow at once.

Why this exists: the `/ai-wiki-full` checklist has ~15 items, and about two
thirds of them are mechanical greps that were being retyped by hand for every
single paper note. Retyping them has two costs — the obvious one, and a worse
one: a check that must be remembered is a check that gets skipped. Everything
here is something a script can decide, so a script decides it.

The three checks that matter most are the ones that fail SILENTLY in Obsidian,
i.e. they look fine until months later:

  * embedded image paths     — a wrong number of `../` renders as nothing at all
  * subarea vs the hub's §2  — a name that does not match sorts to the bottom
                               of the generated 论文地图 and raises no error
  * reciprocal links         — a missing back-link just means the note quietly
                               stops clustering in the graph

Everything the writer still has to judge (is §2 vague? is §8 hard-coded?) is
deliberately NOT here. This checks form, not content.

Usage:
    python check-vault.py <ai-wiki-dir>        # e.g. run from the vault root:
    python check-vault.py 0ai_wiki

    --only <check>[,<check>]   run a subset; names are printed in the summary
    --quiet                    only print checks that found something

Exit status DIVERGES from build-paper-index.py on purpose: this is a gate, not
a report. Hard findings (things that are simply broken) exit 1; soft findings
(wording, suspected letter-labels — a human must judge) exit 0. So the flow can
end with `check-vault.py ... && echo OK` and mean it.

Stdlib only: must run under whatever Python is on PATH, no install step.
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys

# --------------------------------------------------------------------------
# Where the wording rules live.
#
# The banned-term list is PARSED OUT OF note-specs.md rather than duplicated
# here. A duplicated list drifts the first time someone edits the table and not
# the script, and a wording checker that silently stopped checking half the
# terms is worse than no checker. note-specs.md is the single source of truth.
# --------------------------------------------------------------------------
NOTE_SPECS = pathlib.Path(".claude/skills/ai-wiki/references/note-specs.md")
ACTIVE_MD = pathlib.Path(".claude/rules/active.md")

ACTIVE_MAX_BYTES = 6144      # "≤ 6 KB" in active.md's own header
ACTIVE_MAX_LINES = 100
ACTIVE_MAX_POINTER_CHARS = 150

IMG_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")

HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
MD_EMBED = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
WIKILINK = re.compile(r"\[\[([^\]|#]+)")

# Narrow on purpose. "A-最优" and "Fig. 1a" are legitimate; only these shapes
# are the banned "a label that is just a letter" pattern.
LETTER_LABEL = re.compile(r"(?:形状|子方向|分类|支线)\s*[A-E]\b|[A-E]\s*支(?![持])|「[A-E]」")


# note-specs.md ships in two languages depending on how the vault was set up,
# so every pattern below accepts either heading. Matching only one of them
# would make the wording check silently find nothing, which is the one failure
# mode this script exists to prevent.
WORDING_HEADING = re.compile(r"^### (?:措辞要求|Wording requirements).*?(?=^### )",
                             re.MULTILINE | re.DOTALL)
EXCEPTION_LINE = re.compile(r"\*\*(?:例外|Exceptions)\*\*[：:](.+?)(?:\n\n|\Z)", re.DOTALL)

# Terms are quoted 「like this」 in the Chinese table and "like this" in the
# English one. Curly double quotes are included because markdown editors
# substitute them silently.
QUOTED_TERM = re.compile(r"「([^」]+)」|[\"“]([^\"“”]+)[\"”]")

# Header cell of the "do not write" column, in either language.
HEADER_CELLS = {"不要写", "Do not write"}


def quoted_terms(text: str) -> list[str]:
    """Every 「…」 or "…" run in `text`, in order."""
    return [a or b for a, b in QUOTED_TERM.findall(text)]


def load_exceptions(section: str) -> list[str]:
    """Compound terms that contain a banned word but are standard vocabulary.

    Read from note-specs.md's `**例外**：` / `**Exceptions:**` line so the
    exception list lives with the rule it excepts. Without this, 「判决实验」
    (experimentum crucis — the skill's own §5 vocabulary) fires on the ban of
    「判决」 dozens of times, and a checker that cries wolf gets ignored, which
    costs more than it saves.
    """
    m = EXCEPTION_LINE.search(section)
    if not m:
        return []
    return [t.strip() for t in re.findall(r"`([^`]+)`", m.group(1)) if t.strip()]


def load_banned_terms(specs: pathlib.Path) -> tuple[list[str], list[str]]:
    """Pull the banned wording out of note-specs.md's wording-requirements section.

    Two shapes carry terms there, and only the left-hand side of each is banned:
      * table rows       `| 「x」「y」 | 改写成… |`  → column 1 only
      * inline rewrites  `「搞清楚」→「确定」`        → left of the arrow only
    Taking the whole line would ban the replacements too, which is exactly
    backwards.

    Returns (banned, exceptions).
    """
    if not specs.exists():
        return ([], [])
    text = specs.read_text(encoding="utf-8")
    m = WORDING_HEADING.search(text)
    if not m:
        return ([], [])
    section = m.group(0)
    exceptions = load_exceptions(section)

    terms: list[str] = []
    for line in section.splitlines():
        stripped = line.strip()
        if stripped.startswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) < 2 or set(cells[0]) <= set("- :") or cells[0] in HEADER_CELLS:
                continue
            terms += quoted_terms(cells[0])
        elif "→" in stripped or "->" in stripped:
            arrow = "→" if "→" in stripped else "->"
            for pair in re.split(r"[，,]", stripped):
                if arrow in pair:
                    terms += quoted_terms(pair.split(arrow)[0])

    # Drop terms that are themselves generic enough to fire constantly, and the
    # self-describing placeholders used as examples in the table.
    drop = {"这篇的刀", "自造的编号标签（「形状 A」这类）",
            "this paper's cut", "shape A"}
    out = []
    for t in terms:
        t = t.strip()
        if not t or t in drop or len(t) < 2 or t.startswith("{{"):
            continue
        if t not in out:
            out.append(t)
    return (out, exceptions)


def real_hit(line: str, term: str, exceptions: list[str]) -> bool:
    """True if `term` occurs in `line` outside every exception phrase.

    Blank out the exception phrases first, then look for the term in what is
    left. Counting occurrences would be enough for the current list but breaks
    the moment an exception contains the banned term twice.
    """
    masked = line
    for ex in exceptions:
        if term in ex:
            masked = masked.replace(ex, "　" * len(ex))
    return term in masked


def parse_frontmatter(text: str) -> dict[str, str]:
    """Minimal flat YAML reader — mirrors build-paper-index.py deliberately.

    Duplicated rather than imported so each script stays a single file that
    runs with no path setup. Both readers are ~15 lines; keeping them in sync
    is cheaper than making the scripts depend on each other.
    """
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    out: dict[str, str] = {}
    for line in text[3:end].splitlines():
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        k, _, v = line.partition(":")
        v = v.split("#")[0] if k.strip() in ("subarea", "tagline") and '"' not in v else v
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def hub_subarea_names(hub_text: str) -> list[str]:
    """First column of the hub's §2 table — mirrors build-paper-index.py."""
    names: list[str] = []
    in_section = False
    for line in hub_text.splitlines():
        if line.startswith("## "):
            in_section = line.startswith("## 2.")
            continue
        if not in_section or not line.startswith("|"):
            continue
        first = line.split("|")[1].strip().strip("*").strip()
        if not first or set(first) <= set("- :") or first in ("子方向", "#"):
            continue
        names.append(first)
    return names


# --------------------------------------------------------------------------
# Individual checks. Each returns (hard_findings, soft_findings) as lists of
# printable strings.
# --------------------------------------------------------------------------

def check_wording(vault: pathlib.Path, ai_wiki: pathlib.Path) -> tuple[list, list]:
    """Banned wording in prose. SOFT: a few terms are legitimate in context."""
    terms, exceptions = load_banned_terms(vault / NOTE_SPECS)
    if not terms:
        return ([f"could not find the wording-requirements section in {NOTE_SPECS} — wording check skipped"], [])
    # Scope per the checklist: generated/authored prose, not the specs that
    # quote the banned words as examples.
    targets = sorted(ai_wiki.rglob("*.md"))
    for extra in (vault / ACTIVE_MD, vault / "CLAUDE.md",
                  vault / ".claude/rules/my.md", vault / ".claude/rules/permissions.md"):
        if extra.exists():
            targets.append(extra)

    soft = []
    for f in targets:
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for n, line in enumerate(lines, 1):
            hits = [t for t in terms if t in line and real_hit(line, t, exceptions)]
            if hits:
                rel = f.relative_to(vault)
                soft.append(f"{rel}:{n}  {' '.join(hits)}")
    return ([], soft)


def check_placeholders(ai_wiki: pathlib.Path, vault: pathlib.Path) -> tuple[list, list]:
    """Residual {{placeholder}} outside of the template hint comments. HARD."""
    hard = []
    for f in sorted(ai_wiki.rglob("*.md")):
        if "Templates" in f.parts:
            continue  # templates are supposed to be full of {{ }}
        body = HTML_COMMENT.sub("", f.read_text(encoding="utf-8"))
        for n, line in enumerate(body.splitlines(), 1):
            if "{{" in line:
                hard.append(f"{f.relative_to(vault)}: residual placeholder — {line.strip()[:70]}")
    return (hard, [])


def check_embeds(ai_wiki: pathlib.Path, vault: pathlib.Path) -> tuple[list, list]:
    """Every relative image embed must resolve. HARD — this fails silently."""
    hard = []
    for f in sorted(ai_wiki.rglob("*.md")):
        text = f.read_text(encoding="utf-8")
        for target in MD_EMBED.findall(text):
            target = target.split(" ")[0].strip()
            if target.startswith(("http://", "https://", "/")):
                continue
            if not target.lower().endswith(IMG_EXT):
                continue
            if not (f.parent / target).resolve().exists():
                hard.append(f"{f.relative_to(vault)}: broken embed — {target}")
    return (hard, [])


def check_tabs(ai_wiki: pathlib.Path, vault: pathlib.Path) -> tuple[list, list]:
    """Stray TAB characters. HARD.

    Not a style nit: writing LaTeX through a shell heredoc collapses `\\tau`
    into a literal tab, which silently corrupts the maths. A tab in a note is
    almost always that bug. Recorded in active.md's 已知工具坑.
    """
    hard = []
    targets = list(ai_wiki.rglob("*.md")) + list((vault / ".claude/rules").glob("*.md"))
    for f in sorted(targets):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if "\t" in line:
                hard.append(f"{f.relative_to(vault)}:{n}: stray TAB (heredoc-mangled LaTeX?)")
    return (hard, [])


def check_active_md(vault: pathlib.Path) -> tuple[list, list]:
    """active.md's own size discipline. HARD — it loads every session."""
    f = vault / ACTIVE_MD
    if not f.exists():
        return ([f"{ACTIVE_MD} not found"], [])
    raw = f.read_bytes()
    lines = f.read_text(encoding="utf-8").splitlines()
    hard = []
    if len(raw) > ACTIVE_MAX_BYTES:
        hard.append(f"{ACTIVE_MD}: {len(raw)} B > {ACTIVE_MAX_BYTES} B cap")
    if len(lines) > ACTIVE_MAX_LINES:
        hard.append(f"{ACTIVE_MD}: {len(lines)} lines > {ACTIVE_MAX_LINES} cap")
    for n, line in enumerate(lines, 1):
        if line.startswith("- `") and len(line.rstrip()) > ACTIVE_MAX_POINTER_CHARS:
            hard.append(f"{ACTIVE_MD}:{n}: pointer line {len(line.rstrip())} chars > {ACTIVE_MAX_POINTER_CHARS}")
    return (hard, [])


def check_topic_wiring(ai_wiki: pathlib.Path, vault: pathlib.Path) -> tuple[list, list]:
    """subarea↔§2, reciprocal links, and map staleness. All HARD, all silent."""
    papers = ai_wiki / "Research" / "papers"
    topics = ai_wiki / "Research" / "topics"
    if not papers.exists() or not topics.exists():
        return ([f"{papers} or {topics} missing"], [])

    hard = []
    for hub in sorted(topics.glob("*.md")):
        slug = hub.stem
        folder = papers / slug
        hub_text = hub.read_text(encoding="utf-8")
        names = hub_subarea_names(hub_text)
        notes = sorted(folder.glob("*.md")) if folder.exists() else []

        # Map count vs reality — catches "forgot to rerun build-paper-index".
        m = re.search(r"共 \*\*(\d+)\*\* 篇", hub_text)
        if m and int(m.group(1)) != len(notes):
            hard.append(f"{hub.relative_to(vault)}: 论文地图 says {m.group(1)} 篇 but folder has "
                        f"{len(notes)} — rerun build-paper-index.py --maps")

        for note in notes:
            text = note.read_text(encoding="utf-8")
            fm = parse_frontmatter(text)
            rel = note.relative_to(vault)

            # subarea names must match §2 verbatim, or the map row sorts last.
            raw_sub = fm.get("subarea", "").strip()
            if not raw_sub or raw_sub == "—":
                hard.append(f"{rel}: empty subarea — its 论文地图 row will sort to the bottom")
            else:
                for part in [p.strip() for p in raw_sub.split("、") if p.strip()]:
                    if names and part not in names:
                        hard.append(f"{rel}: subarea 「{part}」 is not in {slug} §2 "
                                    f"({' / '.join(names) or 'no §2 table found'})")
            if not fm.get("tagline", "").strip():
                hard.append(f"{rel}: empty tagline — 论文地图 row will be blank")

            # Reciprocal links, both directions.
            if f"[[{slug}]]" not in text:
                hard.append(f"{rel}: no back-link to its hub [[{slug}]]")
            if f"[[{note.stem}]]" not in hub_text:
                hard.append(f"{hub.relative_to(vault)}: no forward link to [[{note.stem}]]")

        # Notes still sitting in papers/ root are un-filed, not an error, but
        # /ai-wiki-full should not be leaving any behind.
    loose = [p for p in papers.glob("*.md")]
    soft = [f"{p.relative_to(vault)}: not filed under any topic folder" for p in sorted(loose)]
    return (hard, soft)


def check_letter_labels(ai_wiki: pathlib.Path, vault: pathlib.Path) -> tuple[list, list]:
    """Labels that are just a letter. SOFT — needs a human to confirm."""
    soft = []
    targets = list(ai_wiki.rglob("*.md")) + list((vault / ".claude/rules").glob("*.md"))
    for f in sorted(targets):
        if "Templates" in f.parts:
            continue
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            hit = LETTER_LABEL.search(line)
            if hit:
                soft.append(f"{f.relative_to(vault)}:{n}: suspected letter-only label — {hit.group(0)}")
    return ([], soft)


# Hubs are neutral literature reviews (note-specs.md, "a hub is a neutral
# review" / 「hub 是中立的文献综述」). Every hub in one vault turned out to carry
# a "why I care" paragraph bending the synthesis toward the user's own project,
# to the point of excluding whole routes because of that project's constraints.
#
# HARD: phrasing whose only job is to relate the review back to "me". Fixed
# here rather than parsed, because it is the rule itself, not a vault's data.
# SOFT: the vault's own application nouns, read from note-specs.md — legitimate
# as quoted subject matter now and then, but in a hub almost always the same
# drift again. Vault-specific, so it lives with the rule, not in this file.
HUB_SELF_REFERENCE = ("为什么我关心", "对我特别重要", "对我的直接后果", "对我的含义",
                      "对我的意义", "对我是", "对我而言", "我这条线", "我这边",
                      "我自己的落点", "why i care", "matters to me",
                      "for my own project", "for my work")
HUB_RULE_SECTION = re.compile(
    r"^### (?:hub 是中立的文献综述|A hub is a neutral review).*?(?=^### )",
    re.MULTILINE | re.DOTALL)
PROJECT_TERM_LINE = re.compile(r"\*\*(?:用户课题词|Project terms)\*\*[：:](.+?)(?:\n\n|\Z)",
                               re.DOTALL)


def load_project_terms(specs: pathlib.Path) -> list[str]:
    if not specs.exists():
        return []
    m = HUB_RULE_SECTION.search(specs.read_text(encoding="utf-8"))
    if not m:
        return []
    line = PROJECT_TERM_LINE.search(m.group(0))
    return [t.strip() for t in re.findall(r"`([^`]+)`", line.group(1))] if line else []


def check_hub_neutral(ai_wiki: pathlib.Path, vault: pathlib.Path) -> tuple[list, list]:
    """Topic hubs must not tie the review to the user's own project."""
    hard, soft = [], []
    terms = load_project_terms(vault / NOTE_SPECS)
    topics = ai_wiki / "Research" / "topics"
    for hub in sorted(topics.glob("*.md")) if topics.exists() else []:
        body = HTML_COMMENT.sub("", hub.read_text(encoding="utf-8"))
        rel = hub.relative_to(vault)
        for n, line in enumerate(body.splitlines(), 1):
            low = line.lower()
            self_ref = [t for t in HUB_SELF_REFERENCE if t in line or t in low]
            if self_ref:
                hard.append(f"{rel}:{n}: relates the review to the user's project — {' '.join(self_ref)}")
            project = [t for t in terms if t in line]
            if project:
                soft.append(f"{rel}:{n}: application term in a hub — {' '.join(project)}")
    return (hard, soft)


CHECKS = {
    "wording": ("banned wording (wording requirements)", check_wording, True),
    "hub-neutral": ("hubs stay neutral reviews", check_hub_neutral, False),
    "placeholders": ("residual {{placeholder}}", check_placeholders, False),
    "embeds": ("image embeds resolve", check_embeds, False),
    "tabs": ("stray TAB / mangled LaTeX", check_tabs, False),
    "active": ("active.md size discipline", check_active_md, False),
    "wiring": ("subarea↔§2, reciprocal links, map count", check_topic_wiring, False),
    "labels": ("letter-only labels", check_letter_labels, False),
}


def use_utf8() -> None:
    """Force UTF-8 on stdout/stderr.

    Must run BEFORE argparse touches the streams: `--help` prints this module's
    docstring, and on a Windows cp1252 console that raises UnicodeEncodeError
    before a single check has run. Calling it at the top of main() rather than
    after parse_args() is the whole fix.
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
    ap.add_argument("ai_wiki_dir", type=pathlib.Path, help="the 0ai_wiki directory")
    ap.add_argument("--only", default=None, help="comma-separated subset of: " + ", ".join(CHECKS))
    ap.add_argument("--quiet", action="store_true", help="only print checks with findings")
    args = ap.parse_args()

    ai_wiki = args.ai_wiki_dir.resolve()
    if not ai_wiki.is_dir():
        print(f"not a directory: {ai_wiki}", file=sys.stderr)
        return 2
    vault = ai_wiki.parent

    wanted = list(CHECKS)
    if args.only:
        wanted = [w.strip() for w in args.only.split(",") if w.strip() in CHECKS]

    total_hard = total_soft = 0
    for name in wanted:
        label, fn, takes_two_first = CHECKS[name]
        if name == "wording":
            hard, soft = fn(vault, ai_wiki)
        elif name == "active":
            hard, soft = fn(vault)
        else:
            hard, soft = fn(ai_wiki, vault)
        total_hard += len(hard)
        total_soft += len(soft)
        if args.quiet and not hard and not soft:
            continue
        status = "OK" if not hard and not soft else f"{len(hard)} hard, {len(soft)} soft"
        print(f"[{name}] {label}: {status}")
        for item in hard:
            print(f"    FAIL  {item}")
        for item in soft:
            print(f"    check {item}")

    print()
    print(f"{total_hard} hard finding(s), {total_soft} to check by hand.")
    if total_hard:
        print("Hard findings are things that are simply broken — fix before delivering.")
    return 1 if total_hard else 0


if __name__ == "__main__":
    raise SystemExit(main())
