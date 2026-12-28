"""The judge calibration set (offline, no API calls).

Usage:
    python calibration_set.py build     # items.jsonl -> golden/calibration/set/ for labelling
    python calibration_set.py report    # agreement per category, pair bias, intent mismatches

Then, in order (plan: docs/test-plans/judge-calibration-set.md):
    python label_runs.py golden/calibration/set          # label blind; do NOT open items.jsonl
    python judge_runs.py golden/calibration/set --repeat 2   # paid, only when the owner asks
    python calibration_set.py report

build checks the items first (schema, pairs, tool outputs against today's synthetic data) and
writes nothing if a check fails. It never touches labels.jsonl or judgments.jsonl.
"""

import argparse
import sys

from bank_eval.calibration import (
    ITEMS_PATH,
    SET_FOLDER,
    blind_labels,
    build_folder,
    calibration_report,
    format_report,
    load_items,
    replay_mismatches,
    validate_items,
)
from bank_eval.cases import load_cases
from bank_eval.judge import RUBRIC_VERSION, load_judgments
from bank_eval.quality import load_labels, same_instrument

GOLDEN_CASES = "golden/cases.jsonl"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("command", choices=["build", "report"])
    args = p.parse_args()

    items = load_items(ITEMS_PATH)
    if args.command == "build":
        problems = validate_items(items, cases := load_cases(GOLDEN_CASES)) + replay_mismatches(
            items, cases
        )
        if problems:
            print("Not built:\n" + "\n".join(f"- {x}" for x in problems))
            return 1
        try:
            build_folder(items, load_cases(GOLDEN_CASES), SET_FOLDER)
        except ValueError as e:
            print(f"Not built: {e}")
            return 1
        kept = sum(not i.dropped for i in items)
        print(f"Built {SET_FOLDER} with {kept} answers ({len(items) - kept} dropped).")
        return 0

    judgments = load_judgments(SET_FOLDER / "judgments.jsonl")
    current = same_instrument(judgments) if judgments else []
    if judgments:
        print(f"Judge {current[-1].judge_model}, rubric {current[-1].rubric_version}")
        if current[-1].rubric_version != RUBRIC_VERSION:
            print(
                f"Warning: the current rubric is {RUBRIC_VERSION}; these verdicts measure another."
            )
    labels = load_labels(SET_FOLDER / "labels.jsonl")
    revised = [lb for lb in labels if lb.revised]
    print("== Blind labels (the first label of each answer) ==")
    print(format_report(calibration_report(items, blind_labels(labels), current)))
    if revised:
        # A revised label was made after seeing the key, so it is not blind: shown separately.
        print(f"\n== With {len(revised)} revised label(s), made after seeing the key ==")
        print(format_report(calibration_report(items, labels, current)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
