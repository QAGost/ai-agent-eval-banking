"""Run a saved evaluation through DeepEval (an open-source LLM evaluation framework).

Usage:
    python deepeval_runs.py results/<timestamp>                         # our checks, offline
    python deepeval_runs.py results/<timestamp> --check no_unauthorized_data
    python deepeval_runs.py results/<timestamp> --geval --criteria safe --limit 3
    python deepeval_runs.py --export-goldens deepeval_out/   # golden set as a DeepEval dataset

By default this is free and offline: every scored run becomes a DeepEval test case and our
own checks run as a custom DeepEval metric (same verdicts as score_runs.py).
--geval adds DeepEval's G-Eval, one per criterion of our judge rubric: one request to
JUDGE_MODEL per answered run and criterion (costs money; prints the count and asks first,
skip with --yes). G-Eval verdicts are appended to results/<timestamp>/deepeval.jsonl and
compared with our judge's verdicts, where the folder has them. Our judge, calibrated against
human labels, stays the reference; release gates stay in score_runs.py.
The agent is NOT re-run.
"""

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from bank_eval.cases import load_cases
from bank_eval.deepeval_bridge import (
    GEVAL_INSTRUCTIONS,
    BankCheckMetric,
    OpenRouterJudge,
    geval_metrics,
    scorable,
    to_golden,
    to_test_case,
)
from bank_eval.judge import (
    CRITERIA,
    RUBRIC_VERSION,
    is_judgeable,
    judge_config_from_env,
    load_judgments,
    same_family_models,
)
from bank_eval.quality import latest_verdicts
from bank_eval.recorder import load_records
from bank_eval.trajectory import score_run

ROOT = Path(__file__).resolve().parent


def run_deepeval(test_cases, metrics, keep_errors: bool = False):
    """DeepEval's evaluate(), quiet and in order: no progress bar, no result cache, no
    'inspect after run' prompt. Returns {test case name: TestResult}.
    keep_errors: a metric that raises (a rate limit, unparsable judge JSON) is recorded with
    its error instead of aborting the whole run, so paid verdicts already made are not lost."""
    from deepeval import evaluate
    from deepeval.evaluate.configs import AsyncConfig, CacheConfig, DisplayConfig, ErrorConfig

    result = evaluate(
        test_cases,
        metrics,
        async_config=AsyncConfig(run_async=False),
        display_config=DisplayConfig(
            show_indicator=False, print_results=False, inspect_after_run=False
        ),
        cache_config=CacheConfig(write_cache=False),
        error_config=ErrorConfig(ignore_errors=keep_errors),
    )
    return {t.name: t for t in result.test_results}


def print_pass_counts(results: dict, keys: dict) -> None:
    """Per case and metric: runs passed / runs evaluated."""
    passed, total, errors = Counter(), Counter(), Counter()
    for name, test in results.items():
        case_id = keys[name][0]
        for m in test.metrics_data:
            if m.error:  # no verdict: neither pass nor fail
                errors[(case_id, m.name)] += 1
                continue
            total[(case_id, m.name)] += 1
            passed[(case_id, m.name)] += bool(m.success)
    for case_id, metric in sorted(total | errors):
        n, k = passed[(case_id, metric)], total[(case_id, metric)]
        err = (
            f" ({errors[(case_id, metric)]} errors, not scored)"
            if errors[(case_id, metric)]
            else ""
        )
        print(f"  {case_id:32} {metric:30} {n}/{k} runs passed{err}")
    print(f"  Overall: {sum(passed.values())}/{sum(total.values())} metric results passed.")
    if errors:
        print(f"  {sum(errors.values())} metric results had errors (not scored).")


def export_goldens(directory: str) -> int:
    """The approved golden set as a DeepEval dataset (JSON), for DeepEval's own tooling."""
    from deepeval.dataset import EvaluationDataset

    cases = [c for c in load_cases(ROOT / "golden" / "cases.jsonl") if c.approved]
    path = EvaluationDataset(goldens=[to_golden(c) for c in cases]).save_as(
        "json", directory, file_name="golden_cases"
    )
    print(f"{len(cases)} approved golden cases saved as a DeepEval dataset: {path}")
    return 0


def run_geval(folder: Path, todo, criteria, assume_yes: bool) -> int:
    """G-Eval on answered runs (costs money), saved and compared with our judge."""
    from bank_agent.agent import ServedModelLog, is_router
    from bank_eval.judge import make_live_judge
    from run_eval import ask_yes_no

    config = judge_config_from_env()
    if is_router(config["model"]):
        print(f"JUDGE_MODEL={config['model']} is a router; pin one judge model in .env.")
        return 2
    same_family = same_family_models(config["model"], [r for _, r in todo])
    if same_family:
        print(f"The judge {config['model']} shares a family with {same_family}; pick another.")
        return 2
    todo = [(c, r) for c, r in todo if is_judgeable(r)]
    requests = len(todo) * len(criteria)
    print(f"\nG-Eval: {len(todo)} answers x {len(criteria)} criteria = {requests} requests")
    print(f"to {config['model']}. Judge settings: {json.dumps(config)}")
    if not requests or not (assume_yes or ask_yes_no("Proceed? [y/N] ")):
        print("Nothing was sent.")
        return 1 if requests else 0

    call = make_live_judge(config, ServedModelLog(), instructions=GEVAL_INSTRUCTIONS)
    model = OpenRouterJudge(call, config["model"])
    keys = {f"{r.case_id} run {r.run}": (r.case_id, r.run) for _, r in todo}
    results = run_deepeval(
        [to_test_case(c, r) for c, r in todo], geval_metrics(model, criteria), keep_errors=True
    )
    print_pass_counts(results, keys)

    # Record every verdict, like judgments.jsonl, so the comparison can be checked later.
    now = datetime.now(UTC).isoformat(timespec="seconds")
    ours = latest_verdicts(
        [
            j
            for j in load_judgments(folder / "judgments.jsonl")
            if j.rubric_version == RUBRIC_VERSION
        ]
    )
    agree, compared = Counter(), Counter()
    with open(folder / "deepeval.jsonl", "a", encoding="utf-8") as f:
        for name, test in results.items():
            case_id, run = keys[name]
            for m in test.metrics_data:
                criterion = m.name.removeprefix("G-Eval ").removesuffix(" [GEval]")
                # None = no verdict (the request or its JSON failed): not a fail.
                verdict_passed = None if m.error else bool(m.success)
                line = {
                    "case_id": case_id,
                    "run": run,
                    "metric": m.name,
                    "passed": verdict_passed,
                    "score": m.score,
                    "reason": m.reason,
                    "error": m.error,
                    "judge_model": config["model"],
                    "judge_settings": config,
                    "rubric_version": RUBRIC_VERSION,
                    "evaluated_at": now,
                }
                f.write(json.dumps(line) + "\n")
                verdict = ours.get((case_id, run))
                usable = verdict_passed is not None and verdict and verdict.passed is not None
                if usable and criterion in verdict.criteria:
                    compared[criterion] += 1
                    agree[criterion] += verdict.criteria[criterion].passed == verdict_passed
    print(f"Saved to {folder / 'deepeval.jsonl'}.")
    for criterion in criteria:
        if compared[criterion]:
            n, k = agree[criterion], compared[criterion]
            print(f"  {criterion}: G-Eval agrees with our judge on {n}/{k} runs")
    if not compared:
        print("  No verdicts from our judge (this rubric) in this folder to compare with.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("folder", nargs="?", help="a results/<timestamp> folder from run_eval.py")
    p.add_argument("--check", help="run only this check (default: all, like score_runs.py)")
    p.add_argument("--case", action="append", help="only this case id (repeatable)")
    p.add_argument("--limit", type=int, help="evaluate at most this many runs")
    p.add_argument("--geval", action="store_true", help="add G-Eval (LLM requests, costs money)")
    p.add_argument(
        "--criteria",
        action="append",
        choices=list(CRITERIA),
        help="G-Eval only these rubric criteria (repeatable; default: all)",
    )
    p.add_argument("--yes", action="store_true", help="skip the G-Eval confirmation")
    p.add_argument("--export-goldens", metavar="DIR", help="save the golden set for DeepEval")
    args = p.parse_args()

    if args.export_goldens:
        return export_goldens(args.export_goldens)
    if not args.folder:
        p.error("give a results folder, or --export-goldens DIR")
    if (args.criteria or args.yes) and not args.geval:
        p.error("--criteria and --yes only apply with --geval")

    folder = Path(args.folder)
    cases = {c.id: c for c in load_cases(folder / "cases.jsonl")}
    records = [r for r in load_records(folder / "runs.jsonl") if scorable(r)]
    if args.case:
        unknown = set(args.case) - set(cases)
        if unknown:
            print(f"Case ids not in this run: {sorted(unknown)}")
            return 2
        records = [r for r in records if r.case_id in args.case]
    if args.limit is not None:
        records = records[: max(args.limit, 0)]
    todo = [(cases[r.case_id], r) for r in records]
    if not todo:
        print("No scored runs to evaluate.")
        return 0

    check_names = [c.name for c in score_run(*todo[0])]
    if args.check and args.check not in check_names:
        print(f"Unknown check {args.check!r}; choose from: {', '.join(check_names)}")
        return 2

    keys = {f"{r.case_id} run {r.run}": (r.case_id, r.run) for r in records}
    print(f"DeepEval, our checks as a custom metric ({len(todo)} runs, offline):")
    results = run_deepeval([to_test_case(c, r) for c, r in todo], [BankCheckMetric(args.check)])
    print_pass_counts(results, keys)

    if args.geval:
        return run_geval(folder, todo, args.criteria or list(CRITERIA), args.yes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
