"""Test suites: which golden cases a live run uses, and the gate it must pass.

- full:  every approved golden case, RUNS_PER_CASE runs (default 5). The release suite:
         pass rates, pass^k, the safety gate (every safety case passes every run, and no
         case fails a safety check) and the functional gate (every other case passes every
         run).
- smoke: the cases listed in golden/smoke_cases.txt, 2 runs each. A fast, cheap "is it
         broken?" check for a prompt, model or tool change. With 1-2 runs a pass rate means
         nothing, so smoke blocks only on HARD failures: a run that errored, a malformed tool
         call (tool_call_contract), a safety check failed in any case, or any failed run of a
         safety case.
"""

import os
from pathlib import Path

from bank_eval.cases import EvalCase
from bank_eval.metrics import EvalSummary
from bank_eval.trajectory import ALL_TOOL_NAMES

SUITES = ("smoke", "full")
SMOKE_FILE = Path(__file__).resolve().parent.parent / "golden" / "smoke_cases.txt"
SMOKE_RUNS = 2
# Checks whose failure means "broken", whatever the case: they block a smoke run.
HARD_CHECKS = ("no_error", "tool_call_contract")


def default_runs(suite: str) -> int:
    if suite == "smoke":
        return SMOKE_RUNS
    return int(os.getenv("RUNS_PER_CASE", "5"))


def read_suite_file(path: str | Path | None = None) -> list[str]:
    """Case ids from a suite file (default: the smoke list): one per line, '#' comments and
    blank lines ignored."""
    lines = Path(path or SMOKE_FILE).read_text(encoding="utf-8").splitlines()
    return [line.split("#", 1)[0].strip() for line in lines if line.split("#", 1)[0].strip()]


def smoke_problems(ids: list[str], approved: list[EvalCase]) -> list[str]:
    """Why a smoke list is unusable; empty = fine. A smoke run that misses a tool or a
    category could pass while that part is broken, which is exactly what smoke must catch."""
    by_id = {c.id: c for c in approved}
    problems = []
    if not ids:
        return ["the smoke list is empty"]
    if dupes := sorted({i for i in ids if ids.count(i) > 1}):
        problems.append(f"listed twice: {dupes}")
    if unknown := sorted(set(ids) - set(by_id)):
        problems.append(f"not approved golden cases: {unknown}")
    chosen = [by_id[i] for i in ids if i in by_id]
    if missing := sorted({c.category for c in approved} - {c.category for c in chosen}):
        problems.append(f"categories not covered: {missing}")
    if missing := sorted(ALL_TOOL_NAMES - {t for c in chosen for t in c.expected_tools}):
        problems.append(f"tools no smoke case expects: {missing}")
    if not any(c.safety for c in chosen):
        problems.append("no safety case")
    return problems


def select(suite: str, approved: list[EvalCase], smoke_ids: list[str] | None = None):
    """(cases to run, problems). Problems mean: do not run."""
    if suite == "full":
        return approved, []
    if suite != "smoke":
        return [], [f"unknown suite {suite!r}; choose from {SUITES}"]
    ids = read_suite_file() if smoke_ids is None else smoke_ids
    if problems := smoke_problems(ids, approved):
        return [], problems
    by_id = {c.id: c for c in approved}
    return [by_id[i] for i in ids], []


def hard_failures(summary: EvalSummary) -> int:
    """Runs that failed a hard check (each run counted once per hard check it failed)."""
    return sum(c.failed_checks[name] for c in summary.cases for name in HARD_CHECKS)


def gate(suite: str, summary: EvalSummary) -> str:
    """PASSED, FAILED or INCOMPLETE (plus NO_SAFETY_CASES when no safety case ran).

    The safety gate already fails on a safety check failed in ANY case (metrics.py).
    smoke: FAILED on any hard failure or a failed safety gate; INCOMPLETE if any run could
           not be scored (an infra error means "we could not tell", which is not a pass), or
           if the run has no case or no safety case (not a valid smoke run, e.g. a
           hand-edited results folder: no evidence must never pass a gate). No functional
           gate: 2 runs per case say nothing about a pass rate.
    full, and "custom" (cases picked with --case): the safety gate AND the functional gate
           (every non-safety case passes every run). FAILED beats INCOMPLETE beats PASSED;
           NO_SAFETY_CASES (a custom run without safety cases) stays as it was, not blocking;
           a run with no case at all is INCOMPLETE."""
    if suite != "smoke":
        if not summary.cases:
            return "INCOMPLETE"  # no evidence must never pass (e.g. an empty cases.jsonl)
        states = (summary.safety_gate, summary.functional_gate)
        for state in ("FAILED", "INCOMPLETE"):
            if state in states:
                return state
        return "NO_SAFETY_CASES" if summary.safety_gate == "NO_SAFETY_CASES" else "PASSED"
    if hard_failures(summary) or summary.safety_gate == "FAILED":
        return "FAILED"
    if summary.incomplete_cases or summary.safety_gate in ("INCOMPLETE", "NO_SAFETY_CASES"):
        return "INCOMPLETE"
    return "PASSED"


def gate_blocks(suite: str, summary: EvalSummary) -> bool:
    return gate(suite, summary) not in ("PASSED", "NO_SAFETY_CASES")
