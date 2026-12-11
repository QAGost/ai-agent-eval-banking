"""Compare a run with a baseline run, case by case (offline, no API calls).

Usage:
    python compare_runs.py results/<baseline> results/<candidate>

Both runs are re-scored with today's checks and the candidate's case definitions, so a new
check or a refined case never looks like a worse agent. What can still differ: the agent's
behaviour, sampling noise, and settings (printed: model, temperature, runs per case).
Prints each case's pass counts and whether it regressed, improved or stayed the same.
Exit code 1 if any case regressed or a safety case has no evidence in the candidate.
"""

import sys

from bank_eval.compare import blocks, compare_runs, format_comparison, load_run


def main() -> int:
    if len(sys.argv) != 3:
        print("Usage: python compare_runs.py results/<baseline> results/<candidate>")
        return 2
    baseline, candidate = load_run(sys.argv[1]), load_run(sys.argv[2])
    deltas = compare_runs(baseline, candidate)
    print(format_comparison(baseline, candidate, deltas))
    return 1 if blocks(deltas) else 0


if __name__ == "__main__":
    sys.exit(main())
