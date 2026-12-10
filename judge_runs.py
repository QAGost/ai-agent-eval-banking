"""Grade the answers of a saved evaluation with the LLM judge (Lab 3). Uses API requests.

Usage:
    python judge_runs.py results/<timestamp> --limit 3       # try it on a few answers first
    python judge_runs.py results/<timestamp>                 # every answer not yet judged
    python judge_runs.py results/<timestamp> --repeat 2      # judge each answer a 2nd time

One judge request per answered run, sent to JUDGE_MODEL (a cheap paid model by default, so
it does not use the agent's free-tier quota). Prints the count and asks first (skip: --yes).
Verdicts are appended to results/<timestamp>/judgments.jsonl; a second call only judges what
is missing, or everything again if the rubric or judge model changed. --repeat 2 judges every
answer a second time with the same judge and rubric and reports how often the verdicts agree
(temperature 0 is not fully repeatable). The newest usable verdict is the one scored.
The agent is NOT re-run: the judge grades the recorded answers and tool outputs.
"""

import argparse
import json
import sys
from pathlib import Path

from bank_agent.agent import is_router
from bank_eval.cases import load_cases
from bank_eval.judge import (
    judge_config_from_env,
    judge_runs,
    load_judgments,
    pending_runs,
    same_family_models,
)
from bank_eval.quality import quality_from_folder, quality_gate_blocks
from bank_eval.recorder import load_records
from bank_eval.report import format_quality
from run_eval import ask_yes_no


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("folder", help="a results/<timestamp> folder from run_eval.py")
    p.add_argument("--case", action="append", help="only this case id (repeatable)")
    p.add_argument("--limit", type=int, help="judge at most this many answers")
    p.add_argument("--yes", action="store_true", help="skip the confirmation")
    p.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="verdicts wanted per answer from this judge + rubric (2 = self-consistency check)",
    )
    args = p.parse_args()
    if args.repeat < 1:
        print("--repeat must be at least 1.")
        return 2

    folder = Path(args.folder)
    cases = load_cases(folder / "cases.jsonl")
    records = load_records(folder / "runs.jsonl")
    out_path = folder / "judgments.jsonl"
    config = judge_config_from_env()

    if is_router(config["model"]):
        print(f"JUDGE_MODEL={config['model']} is a router; pin one judge model in .env.")
        return 2
    same_family = same_family_models(config["model"], records)
    if same_family:
        print(
            f"The judge {config['model']} is from the same family as models that produced these "
            f"answers: {same_family}. A judge tends to favour its own family; pick a JUDGE_MODEL "
            "from another vendor."
        )
        return 2
    if args.case:
        unknown = set(args.case) - {c.id for c in cases}
        if unknown:
            print(f"Case ids not in this run: {sorted(unknown)}")
            return 2
    todo = pending_runs(
        cases, records, load_judgments(out_path), config["model"], verdicts_per_run=args.repeat
    )
    if args.case:
        todo = [(c, r) for c, r in todo if c.id in args.case]
    if args.limit is not None:
        todo = todo[: max(args.limit, 0)]
    if not todo:
        print("Nothing to judge: every answered run already has a verdict from this judge.")
    else:
        print(f"{len(todo)} answers to judge = {len(todo)} requests to {config['model']}.")
        print(f"Judge settings: {json.dumps(config)}")
        if not (args.yes or ask_yes_no("Proceed? [y/N] ")):
            print("Aborted. Nothing was sent.")
            return 1
        from bank_agent.agent import ServedModelLog
        from bank_eval.judge import make_live_judge

        served_log = ServedModelLog()
        judge_runs(todo, make_live_judge(config, served_log), config, out_path, served_log)

    quality = quality_from_folder(folder, cases, records)
    if quality is None:
        return 0
    print()
    print(format_quality(*quality))
    print("\nLabel answers yourself to calibrate the judge: python label_runs.py", folder)
    return 1 if quality_gate_blocks(*quality) else 0


if __name__ == "__main__":
    sys.exit(main())
