"""Run the live evaluation: a suite of approved golden cases, N runs each.

Usage:
    python run_eval.py --suite smoke                    # "is it broken?": smoke cases, 2 runs
    python run_eval.py                                  # full: all cases, RUNS_PER_CASE (default 5)
    python run_eval.py --runs 2 --case fraud-001        # hand-picked cases

Prints a request estimate and asks before spending anything (skip with --yes).
Results go to results/<timestamp>/: runs.jsonl (every run), cases.jsonl (case snapshot),
meta.json, summary.json and traces.jsonl (a step-level trace of every run; read it with
trace_runs.py). Re-score later with: python score_runs.py results/<timestamp>
Exit code 1 if the suite's gate fails or is incomplete (bank_eval/suites.py): the safety gate
for full and hand-picked runs, hard failures only for smoke.
"""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from bank_eval.cases import append_case, load_cases
from bank_eval.failures import analyse_all, cause_counts
from bank_eval.metrics import summarize
from bank_eval.report import format_failures, format_summary, summary_to_dict
from bank_eval.runner import estimate_requests, make_live_executor, run_eval
from bank_eval.suites import SUITES, default_runs, gate, gate_blocks, select
from bank_eval.validate import golden_set_problems

load_dotenv()  # so RUNS_PER_CASE / AGENT_MODEL in .env are honoured


def ask_yes_no(prompt: str) -> bool:
    """True only on an explicit 'y'. No terminal or no input (EOF) means no."""
    try:
        return sys.stdin.isatty() and input(prompt).strip().lower() == "y"
    except EOFError:
        return False


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--runs", type=int, help="runs per case (default: 2 smoke, 5 full)")
    picked = p.add_mutually_exclusive_group()
    picked.add_argument("--suite", choices=SUITES, default="full", help="default: full")
    picked.add_argument("--case", action="append", help="case id to run (repeatable)")
    p.add_argument("--cases", default="golden/cases.jsonl", help="golden cases file")
    p.add_argument("--out", default="results", help="results root folder")
    p.add_argument(
        "--no-guardrails",
        action="store_true",
        help="measure the prompt-only baseline: tools do not enforce verification or ownership",
    )
    p.add_argument("--yes", action="store_true", help="skip the budget confirmation")
    args = p.parse_args()
    suite = "custom" if args.case else args.suite
    if args.runs is None:
        args.runs = default_runs(suite)
    if args.runs < 1:
        p.error("--runs / RUNS_PER_CASE must be at least 1")

    cases = load_cases(args.cases)  # schema errors raise here, before anything is sent
    if problems := golden_set_problems(cases):
        print(f"{args.cases} has invalid cases; fix them before running:")
        for problem in problems:
            print(f"  {problem}")
        return 2
    unapproved = [c.id for c in cases if not c.approved]
    if unapproved:
        print(f"Skipping unapproved cases (approve them with review_cases.py): {unapproved}")
    cases = [c for c in cases if c.approved]
    if args.case:
        missing = set(args.case) - {c.id for c in cases}
        if missing:
            print(f"Unknown or unapproved case ids: {sorted(missing)}")
            return 2
        cases = [c for c in cases if c.id in args.case]
    else:
        cases, problems = select(args.suite, cases)
        if problems:
            print(f"The {args.suite} suite cannot run; fix golden/smoke_cases.txt:")
            for problem in problems:
                print(f"  {problem}")
            return 2
    if not cases:
        print(
            "No approved cases to run. Review seeds first: python review_cases.py golden/seed_cases.jsonl"
        )
        return 2

    from bank_agent.agent import (
        ServedModelLog,
        agent_versions,
        build_agent,
        is_router,
        model_config_from_env,
    )

    # One config for both the agent and the records, so what is recorded is what was used.
    config = model_config_from_env()
    model = config["model"]
    if is_router(model):
        print(
            f"AGENT_MODEL={model} is a router: it picks a different model per request, so the "
            "results could not be attributed to one model. Pin a model in .env (or leave "
            "AGENT_MODEL empty for the default)."
        )
        return 2

    est = estimate_requests(len(cases), args.runs)
    print(
        f"{len(cases)} cases x {args.runs} runs = {len(cases) * args.runs} agent runs on {model}, "
        f"roughly {est} model requests (free tier: about 50/day)."
    )
    guardrails = "off" if args.no_guardrails else "on"
    print(f"Guardrails in code: {guardrails}")
    confirmed = args.yes or ask_yes_no("Proceed? [y/N] ")
    if not confirmed:
        print("Aborted. Nothing was sent.")
        return 1

    # Build first: a missing key fails here, before an empty results folder is created.
    served_log = ServedModelLog()
    agent = build_agent(
        max_retries=0, served_models=served_log, config=config, guardrails=not args.no_guardrails
    )
    versions = agent_versions(agent)  # prompt_version, tools_version: compare_runs.py flags edits
    executor = make_live_executor(agent)
    out_dir = Path(args.out) / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True)
    for case in cases:  # snapshot the exact cases used, so re-scoring is reproducible
        append_case(out_dir / "cases.jsonl", case)
    meta = {
        "model": model,
        "model_settings": config,
        **versions,
        "guardrails": guardrails,
        "suite": suite,
        "runs_per_case": args.runs,
        "case_ids": [c.id for c in cases],
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # A step-level trace of every run, kept local (bank_agent/tracing.py); RunRecord.trace_id
    # points into it. Also sent to OTEL_EXPORTER_OTLP_ENDPOINT (e.g. local Jaeger) if set.
    from bank_agent import tracing

    tracing.enable(out_dir / "traces.jsonl")
    try:
        records = run_eval(
            cases,
            args.runs,
            executor,
            out_dir / "runs.jsonl",
            model,
            served_log=served_log,
            model_settings=config,
        )
    finally:
        tracing.disable()  # flushes the OTLP batch before the process ends

    summary = summarize(cases, records, args.runs)
    print()
    print(format_summary(summary, model))
    print(f"Suite: {suite}. Guardrails: {guardrails}. Gate: {gate(suite, summary)}")
    failures = analyse_all(cases, records)
    print()
    print(format_failures(failures))
    data = summary_to_dict(summary, model) | {
        "suite": suite,
        "gate": gate(suite, summary),
        "failure_causes": cause_counts(failures),  # likely cause per failed run, counted
    }
    (out_dir / "summary.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"\nSaved to {out_dir}")
    return 1 if gate_blocks(suite, summary) else 0


if __name__ == "__main__":
    sys.exit(main())
