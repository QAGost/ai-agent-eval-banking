"""Write an HTML report for saved evaluation runs (offline, no API calls).

Usage:
    python report_runs.py results/<timestamp> [results/<timestamp> ...]

Writes report.html into each folder: summary and gates, per-case table, and every run with
its tool calls, check reasons, judge verdicts and human label. Open it in a browser.
The numbers match score_runs.py (same functions); this only adds the per-run detail.
"""

import argparse
import sys

from bank_eval.html_report import write_report


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("folders", nargs="+", help="results/<timestamp> folder(s) from run_eval.py")
    args = p.parse_args()
    for folder in args.folders:
        print(f"Wrote {write_report(folder)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
