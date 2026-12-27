"""Re-score a saved evaluation offline (no API calls).

Usage:
    python score_runs.py results/<timestamp>

Uses the case snapshot saved with the run, so a later change to golden/cases.jsonl does
not silently change old results. Useful after improving the scoring checks.
A failure-analysis section names, for each failed run, the likely cause and the step where it
first went wrong (bank_eval/failures.py).
If the run was judged (judge_runs.py), the answer-quality section and the judge's
calibration against human labels (label_runs.py) are printed too.
Exit code 1 if the run's suite gate fails or is incomplete (smoke: hard failures; full and
older runs without a suite: the safety gate), or the quality gate does so while the judge is
calibrated.
"""

import json
import sys
from pathlib import Path

from bank_eval.cases import load_cases
from bank_eval.failures import analyse_all
from bank_eval.metrics import summarize
from bank_eval.quality import quality_from_folder, quality_gate_blocks
from bank_eval.recorder import load_records
from bank_eval.report import format_failures, format_quality, format_summary
from bank_eval.suites import gate, gate_blocks


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: python score_runs.py results/<timestamp>")
        return 1
    folder = Path(sys.argv[1])
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    cases = load_cases(folder / "cases.jsonl")
    records = load_records(folder / "runs.jsonl")
    summary = summarize(cases, records, meta["runs_per_case"])
    print(format_summary(summary, meta["model"]))
    suite = meta.get("suite", "full")  # runs from before suites were full or hand-picked
    print(f"Suite: {suite}. Gate: {gate(suite, summary)}")
    failed = gate_blocks(suite, summary)
    print()
    print(format_failures(analyse_all(cases, records)))

    quality = quality_from_folder(folder, cases, records)
    if quality is not None:
        print()
        print(format_quality(*quality))
        failed = failed or quality_gate_blocks(*quality)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
