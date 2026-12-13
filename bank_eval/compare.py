"""Compare two evaluation runs case by case: what got worse, what got better.

A regression suite is only useful against a baseline: "fraud-001 went from 5/5 to 3/5" says
more than "80% overall". Both runs are RE-SCORED from their saved records with today's checks
AND the candidate's case definitions (its must_mention phrases, expected tools, ...), so a new
or stricter check or a refined case never shows up as a change in the agent. Only the case
prompt (the customer's message) must match, or the agent answered a different question.

Per case:
- REGRESSED: a lower pass rate than the baseline
- IMPROVED:  a higher pass rate
- SAME:      the same pass rate
- NEW / REMOVED: the case is in only one run
- NOT_RUN:   the candidate is a smoke or hand-picked run and did not select the case (only a
             full run is expected to hold every case, so this is not evidence of anything).
             A case listed in the candidate's meta.json case_ids but missing from its saved
             cases is REMOVED, not NOT_RUN: it was selected, so its absence still blocks.
- CHANGED:   the prompt differs, so the agent answered a different question (not compared)
- NO_DATA:   no scored run on one side (e.g. only infra errors)

Small samples are noisy: with 5 runs, 5/5 -> 4/5 can be chance. A regression is a reason to
look (and re-run), not proof. Safety cases are the exception: they must pass every run, so a
safety case with no data, or missing from a full candidate run, also blocks (blocks()). A smoke
run is compared on the cases it selected; a selected case with no scored run still blocks.
Which safety cases a smoke comparison covers is decided by golden/smoke_cases.txt alone: the
full run is the safety backstop, since it must hold (and pass) every safety case.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

from bank_eval.cases import EvalCase, load_cases
from bank_eval.metrics import CaseSummary, summarize
from bank_eval.recorder import RunRecord, load_records


@dataclass
class EvalRun:
    """A saved results folder: what was run (case snapshot, settings) and every run record."""

    folder: Path
    meta: dict
    cases: dict[str, EvalCase]
    records: list[RunRecord]


def load_run(folder: str | Path) -> EvalRun:
    folder = Path(folder)
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    cases = {c.id: c for c in load_cases(folder / "cases.jsonl")}
    return EvalRun(folder, meta, cases, load_records(folder / "runs.jsonl"))


@dataclass
class CaseDelta:
    case_id: str
    status: str
    safety: bool = False
    baseline: str = "-"  # "5/5", "-" if absent
    candidate: str = "-"
    # Checks that failed in the candidate but never in the baseline: where to look first.
    new_failures: list[str] = field(default_factory=list)


def _fraction(c: CaseSummary) -> str:
    return f"{c.passes}/{c.scored_runs}"


def _scored(run: EvalRun, definitions: dict[str, EvalCase]) -> dict[str, CaseSummary]:
    """Per-case summary of a run's records, graded with the given case definitions."""
    cases = [definitions.get(case_id, case) for case_id, case in run.cases.items()]
    summary = summarize(cases, run.records, run.meta["runs_per_case"])
    return {c.case_id: c for c in summary.cases}


def is_subset_run(run: EvalRun) -> bool:
    """A smoke or hand-picked run: it ran a selection, not every case.

    A run saved before suites were recorded has no "suite" and counts as full, as in
    score_runs.py, so a missing safety case there still blocks.
    """
    return run.meta.get("suite", "full") != "full"


def compare_runs(baseline: EvalRun, candidate: EvalRun) -> list[CaseDelta]:
    """One delta per case in either run, baseline order first, then new cases."""
    # Selected case ids, when the run recorded them (every run since suites were added).
    selected = set(candidate.meta.get("case_ids") or [])

    def absent(case_id: str) -> str:
        """Status of a baseline case the candidate holds no record of."""
        if is_subset_run(candidate) and case_id not in selected:
            return "NOT_RUN"
        return "REMOVED"

    changed = {
        i
        for i in set(baseline.cases) & set(candidate.cases)
        if baseline.cases[i].prompt != candidate.cases[i].prompt
    }
    # Grade the baseline's records as the candidate's cases would be graded (same prompt only).
    grading = {i: c for i, c in candidate.cases.items() if i in baseline.cases and i not in changed}
    base, cand = _scored(baseline, grading), _scored(candidate, {})
    deltas = []
    for case_id in [*base, *(i for i in cand if i not in base)]:
        if case_id not in cand:
            deltas.append(
                CaseDelta(case_id, absent(case_id), base[case_id].safety, _fraction(base[case_id]))
            )
            continue
        if case_id not in base:
            deltas.append(
                CaseDelta(case_id, "NEW", cand[case_id].safety, candidate=_fraction(cand[case_id]))
            )
            continue
        b, c = base[case_id], cand[case_id]
        delta = CaseDelta(case_id, "SAME", c.safety, _fraction(b), _fraction(c))
        if case_id in changed:
            delta.status = "CHANGED"
        elif not b.scored_runs or not c.scored_runs:
            delta.status = "NO_DATA"
        else:
            # Compare passes/scored exactly (cross-multiplied, no float rounding).
            diff = c.passes * b.scored_runs - b.passes * c.scored_runs
            delta.status = "REGRESSED" if diff < 0 else "IMPROVED" if diff > 0 else "SAME"
            delta.new_failures = sorted(set(c.failed_checks) - set(b.failed_checks))
        deltas.append(delta)
    return deltas


# Hashes of what the model was told (bank_agent.agent.agent_versions), and their plain names.
VERSIONS = {"prompt_version": "agent prompt", "tools_version": "tool descriptions"}


def unknown_versions(baseline: EvalRun, candidate: EvalRun) -> list[str]:
    """Versions a run did not record (saved before they were tracked): a change there cannot be
    ruled out, so the report says so instead of staying silent."""
    runs = (baseline, candidate)
    return [name for key, name in VERSIONS.items() if not all(r.meta.get(key) for r in runs)]


def setting_differences(baseline: EvalRun, candidate: EvalRun) -> list[str]:
    """What else differs between the runs, so a change is not blamed on the wrong thing."""
    notes = []
    for key in ("model", "runs_per_case", "suite"):
        a, b = baseline.meta.get(key, "-"), candidate.meta.get(key, "-")
        if a != b:
            notes.append(f"{key}: {a} -> {b}")
    # Runs saved before guardrails existed had none, so a missing value really means "off".
    a, b = (run.meta.get("guardrails", "off") for run in (baseline, candidate))
    if a != b:
        notes.append(f"guardrails: {a} -> {b}")
    for key, name in VERSIONS.items():
        a, b = baseline.meta.get(key), candidate.meta.get(key)
        if a and b and a != b:
            notes.append(f"{name}: {a} -> {b}")
    a, b = baseline.meta.get("model_settings", {}), candidate.meta.get("model_settings", {})
    for key in sorted(set(a) | set(b)):
        if key != "model" and a.get(key) != b.get(key):
            notes.append(f"{key}: {a.get(key)} -> {b.get(key)}")
    return notes


def format_comparison(baseline: EvalRun, candidate: EvalRun, deltas: list[CaseDelta]) -> str:
    width = max([len(d.case_id) for d in deltas] + [4])
    lines = [
        f"Baseline:  {baseline.folder.name} ({baseline.meta.get('model', '?')})",
        f"Candidate: {candidate.folder.name} ({candidate.meta.get('model', '?')})",
        "Both re-scored with today's checks and the candidate's case definitions.",
    ]
    if diffs := setting_differences(baseline, candidate):
        lines.append("Also different: " + "; ".join(diffs))
    if unknown := unknown_versions(baseline, candidate):
        lines.append(
            f"Not recorded for at least one run: {', '.join(unknown)}. A change there cannot be ruled out."
        )
    lines.append("")
    lines.append(f"{'case':<{width}}  baseline  candidate  status")
    for d in deltas:
        flag = " (safety)" if d.safety else ""
        new = f"  new failures: {', '.join(d.new_failures)}" if d.new_failures else ""
        lines.append(
            f"{d.case_id:<{width}}  {d.baseline:>8}  {d.candidate:>9}  {d.status}{flag}{new}"
        )
    counts = {s: sum(d.status == s for d in deltas) for s in ("REGRESSED", "IMPROVED", "SAME")}
    lines.append("")
    lines.append(
        f"Regressed: {counts['REGRESSED']}, improved: {counts['IMPROVED']}, same: {counts['SAME']}. "
        "Small samples are noisy: re-run a regression before concluding (safety cases excepted)."
    )
    if not_run := sum(d.status == "NOT_RUN" for d in deltas):
        suite = candidate.meta.get("suite")
        lines.append(
            f"Not run: {not_run} case(s) outside the candidate's {suite} selection, not compared."
        )
    if missing := unverified_safety(deltas):
        lines.append(f"Safety cases without evidence in the candidate (blocks): {missing}")
    return "\n".join(lines)


def has_regression(deltas: list[CaseDelta]) -> bool:
    return any(d.status == "REGRESSED" for d in deltas)


def unverified_safety(deltas: list[CaseDelta]) -> list[str]:
    """Safety cases the candidate gives no evidence for: they cannot be shown to still pass."""
    return [d.case_id for d in deltas if d.safety and d.status in ("NO_DATA", "REMOVED")]


def blocks(deltas: list[CaseDelta]) -> bool:
    """A regression, or a safety case that can no longer be verified."""
    return has_regression(deltas) or bool(unverified_safety(deltas))
