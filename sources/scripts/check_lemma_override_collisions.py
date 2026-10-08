"""Safety gate: check candidate lemma_overrides entries for collisions
before they go into config.yml.

WHY THIS EXISTS: lemma_overrides is global and per-language (config.py,
NlpRoutingSettings.lemma_overrides). A single entry applies to every request
in that language, forever, regardless of which topic or dataset is being
matched. Two ways this silently breaks something that used to work:

  1. Surface-form collision: the override key equals (or is a substring
     match risk for) a word already used as a required anchor in an
     existing dataset phrase (host_status.yml etc). The override would
     fire there too, changing that phrase's lemma and potentially breaking
     an existing, working grammar frame anchor.
  2. Lemma-target collision: the override's TARGET lemma equals a lemma
     some other frame already anchors on, for an unrelated reason. This
     would make our new override accidentally satisfy that other frame's
     anchor requirement too.

This script checks both directions against every .yml under
YAML/routing/nlp/datasets/ and YAML/routing/nlp/actions/, plus config.yml's existing
lemma_overrides for other languages (in case the same override key is ever
reused cross-language by mistake), and prints a pass/fail per candidate.

It does NOT run Stanza -- it is a static grep-based check, meant to run
before a new override is added, in addition to (not instead of) empirically
testing the candidate phrase with diagnose_hebrew_tech_terms.py. A clean
result here means "nothing existing already depends on this exact string,"
not "this override is linguistically correct."

Usage:
    python3 scripts/check_lemma_override_collisions.py
(run from sources/, same convention as the other diagnose_* scripts)
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# Candidates under review -- edit this list as new overrides are proposed.
# Each entry: (language, surface_key, target_lemma, source_note)
CANDIDATE_OVERRIDES = [
    ("he", "גובים", "גוב", "Airflow/Slurm 'jobs' plural -- Stanza mislemmatizes to גבה (real verb 'collects')"),
    ("he", "דוקר", "דוקר", "Docker -- Stanza mislemmatizes to דקר (real verb 'stabs')"),
    ("he", "ראנץ", "בראנץ", "git branch, fragment surviving a wrong ב-split of standalone בראנץ"),
]

DATASET_ROOTS = [
    "YAML/routing/nlp/datasets",
    "YAML/routing/nlp/actions",
]
CONFIG_FILE = "config.yml"


# Load text files.
def _load_text_files(roots: list[str]) -> dict[str, str]:
    contents: dict[str, str] = {}
    for root in roots:
        root_path = Path(root)
        if not root_path.exists():
            print(f"WARNING: {root} not found relative to cwd -- run this from sources/", file=sys.stderr)
            continue
        for path in root_path.rglob("*.yml"):
            contents[str(path)] = path.read_text(encoding="utf-8")
    config_path = Path(CONFIG_FILE)
    if config_path.exists():
        contents[str(config_path)] = config_path.read_text(encoding="utf-8")
    return contents


def _whole_word_matches(text: str, term: str) -> list[str]:
    """Find lines where `term` appears as a standalone word, not as a
    substring of a longer word. Hebrew has no word-boundary \\b support in
    the usual sense (letters are all "word" chars), so we check for the
    term flanked by non-Hebrew-letter characters or string edges instead.
    """
    pattern = re.compile(
        r"(?<![\u0590-\u05FF])" + re.escape(term) + r"(?![\u0590-\u05FF])"
    )
    hits = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if pattern.search(line):
            hits.append(f"line {line_no}: {line.strip()}")
    return hits


# Run the command-line entry point for this module.
def main() -> int:
    files = _load_text_files(DATASET_ROOTS)
    if not files:
        print("No dataset/action/config files found -- check working directory.")
        return 1

    any_collision = False
    for language, surface_key, target_lemma, note in CANDIDATE_OVERRIDES:
        print(f"\n=== {language}:'{surface_key}' -> '{target_lemma}' ===")
        print(f"    ({note})")
        found_any = False
        for path, text in files.items():
            for term, role in ((surface_key, "surface key"), (target_lemma, "target lemma")):
                hits = _whole_word_matches(text, term)
                if hits:
                    found_any = True
                    any_collision = True
                    print(f"  COLLISION [{role}='{term}'] in {path}:")
                    for hit in hits:
                        print(f"    {hit}")
        if not found_any:
            print("  clean -- no existing dataset/action/config file uses this string")

    print()
    if any_collision:
        print("RESULT: at least one collision found above -- review before adding to config.yml")
        return 1
    print("RESULT: all candidates clean against current datasets/actions/config")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
