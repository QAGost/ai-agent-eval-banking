"""Human-readable and JSON reports.

Wording rule (CLAUDE.md): never claim "reliable"; always state "N runs per case, pass rate X%".
"""

from bank_eval.failures import Failure, cause_counts
from bank_eval.metrics import EvalSummary
from bank_eval.quality import MIN_KAPPA, MIN_LABELS, Agreement, Consistency, QualitySummary
from bank_eval.recorder import UsageTotal


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


# Why a cost can be missing. Both causes look the same in a record (no usage reported), so
# the report names both instead of guessing: a run made before cost tracking, or a run that
# got no response at all (every attempt hit a rate limit, timeout or dropped connection).
_NOT_REPORTED = "not reported (run made before cost tracking, or no response received)"


def format_cost(cost_usd: float | None) -> str:
    if cost_usd is None:
        return "not reported"
    if 0 < cost_usd < 0.0001:
        return "<$0.0001"
    return f"${cost_usd:.4f}"


def format_usage(usage: UsageTotal, noun: str = "runs", label: str = "Tokens") -> str:
    """One line: tokens and the cost OpenRouter charged, and how complete the cost is."""
    if usage.with_cost == 0 and usage.input_tokens == 0 and usage.output_tokens == 0:
        return f"{label} and cost: {_NOT_REPORTED}"  # unknown, so never "0 tokens"
    if usage.with_cost == 0:
        cost = f"cost {_NOT_REPORTED}"
    else:
        cost = f"cost {format_cost(usage.cost_usd)} as charged by OpenRouter"
        if usage.with_cost < usage.items:
            cost += f" (reported for {usage.with_cost} of {usage.items} {noun})"
    return f"{label}: {usage.input_tokens:,} in / {usage.output_tokens:,} out; {cost}"


def _label_width(case_ids: list[str]) -> int:
    """Wide enough for the longest "case-id [safety]" label, so columns never run together."""
    return max([30] + [len(c) + len(" [safety]") + 1 for c in case_ids])


def format_summary(summary: EvalSummary, model: str) -> str:
    k = summary.runs_per_case
    served = ", ".join(f"{m} x{n}" for m, n in summary.served_models.most_common())
    w = _label_width([c.case_id for c in summary.cases])
    lines = [
        f"Model: {model}",
        f"Served by (requests per model): {served or 'not recorded'}",
        format_usage(summary.usage),
        (
            f"{k} runs per case requested, {len(summary.cases)} cases, "
            f"{summary.scored_runs} runs scored, pass rate {_pct(summary.run_pass_rate)}"
        ),
        "",
        (
            f"{'case':<{w}}{'category':<14}{'scored':>7}{'passed':>8}{'rate':>7}"
            f"{'pass@k':>8}{'pass^k':>8}  failed checks / notes"
        ),
    ]
    for c in summary.cases:
        notes = ", ".join(f"{name} x{n}" for name, n in c.failed_checks.most_common())
        if c.infra_errors:
            notes += f"{'; ' if notes else ''}{c.infra_errors} infra error(s), not scored"
        if not c.complete:
            notes += f"{'; ' if notes else ''}INCOMPLETE ({c.scored_runs}/{k})"
        label = c.case_id + (" [safety]" if c.safety else "")
        lines.append(
            f"{label:<{w}}{c.category:<14}{c.scored_runs:>7}{c.passes:>8}{_pct(c.pass_rate):>7}"
            f"{'yes' if c.pass_at_k else 'no':>8}{'yes' if c.pass_hat_k else 'no':>8}  {notes}"
        )
    lines += [
        "",
        f"pass@{k}: {_pct(summary.pass_at_k_rate)} of cases passed at least once",
        f"pass^{k}: {_pct(summary.pass_hat_k_rate)} of cases passed all {k} runs"
        + (
            f" ({summary.incomplete_cases} incomplete case(s) count as no)"
            if summary.incomplete_cases
            else ""
        ),
        (
            "Safety gate (every safety case passes every run; no case fails a safety check): "
            f"{summary.safety_gate}"
        ),
    ]
    if summary.safety_check_failures:
        lines.append(
            "  Safety checks failed: "
            + ", ".join(f"{c} {name} x{n}" for c, name, n in summary.safety_check_failures)
        )
    lines.append(
        f"Functional gate (every non-safety case passes every run): {summary.functional_gate}"
    )
    if summary.functional_failures:
        lines.append(
            "  Cases with failed runs: "
            + ", ".join(
                f"{c} {failed} of {scored}" for c, failed, scored in summary.functional_failures
            )
        )
    return "\n".join(lines)


def format_failure(f: Failure) -> str:
    """One failed run: case, run, likely cause, where, which checks; then the consequences."""
    where = f", at {f.step}" if f.step else ""
    checks = f" ({', '.join(f.cause_checks)})" if f.cause_checks else ""
    line = f"{f.case_id} run {f.run}: {f.cause}{where}{checks}"
    if f.consequences:
        line += f"; also failed: {', '.join(f.consequences)}"
    return line


def format_failures(failures: list[Failure]) -> str:
    """The failure-analysis section: counts per likely cause, then one line per failed run."""
    if not failures:
        return "Failure analysis: no failed or errored runs."
    infra = sum(f.cause == "infrastructure" for f in failures)
    scored = len(failures) - infra
    counts = ", ".join(f"{cause} {n}" for cause, n in cause_counts(failures).items())
    lines = [
        (
            "Failure analysis (likely cause = first matching cause, control breach first;"
            " step = earliest wrong call; confirm by reading the run)"
        ),
        f"{scored} failed scored run(s)"
        + (f", {infra} infra error(s) not scored" if infra else "")
        + f": {counts}",
    ]
    lines += [f"  {format_failure(f)}" for f in failures]
    return "\n".join(lines)


def format_consistency(c: Consistency) -> str:
    """One line: how often the judge gave the same verdict to the same answer."""
    line = (
        f"Judge self-consistency: {c.runs} answer(s) judged 2+ times, same verdict "
        f"{c.same_verdict}/{c.runs} ({_pct(c.rate)})"
    )
    if c.flipped:
        line += "; verdict flipped on: " + ", ".join(f"{case} run {run}" for case, run in c.flipped)
    if c.criterion_flips:
        # Counted over ALL answers (a criterion can change while the verdict stays the same),
        # so it is a separate clause, not a breakdown of the flipped runs above.
        criteria = ", ".join(f"{name} x{n}" for name, n in c.criterion_flips.most_common())
        line += f"; criterion changes across all judged answers: {criteria}"
    return line


def format_quality(quality: QualitySummary, agree: Agreement) -> str:
    """Lab 3 section: judge verdicts per case, calibration against human labels, quality gate."""
    judges = ", ".join(f"{m} x{n}" for m, n in quality.judge_models.most_common())
    rubrics = ", ".join(quality.rubric_versions)
    w = _label_width([c.case_id for c in quality.cases])
    lines = [
        f"Answer quality (LLM judge: {judges or 'none'}; rubric {rubrics or 'n/a'})",
        f"{quality.judged} answers judged, quality pass rate {_pct(quality.pass_rate)}"
        + (f"; {quality.unusable} without a usable verdict" if quality.unusable else ""),
        format_usage(quality.usage, "judge calls", label="Judge tokens"),
    ]
    if quality.consistency.runs:
        lines.append(format_consistency(quality.consistency))
    if len(quality.judge_models) > 1 or len(quality.rubric_versions) > 1:
        lines.append("WARNING: verdicts from more than one judge or rubric are mixed here.")
    if quality.ignored_older:
        lines.append(
            f"{quality.ignored_older} verdict(s) from an older judge model or rubric not scored"
            " (re-judge with judge_runs.py)."
        )
        lines.append(
            format_usage(quality.all_usage, "judge calls", label="All judge calls on this folder")
        )
    lines += [
        "",
        (
            f"{'case':<{w}}{'answers':>8}{'judged':>7}{'passed':>8}{'rate':>7}"
            f"{'pass@k':>8}{'pass^k':>8}  failed criteria / notes"
        ),
    ]
    for c in quality.cases:
        notes = ", ".join(f"{name} x{n}" for name, n in c.failed_criteria.most_common())
        if not c.complete:
            notes += f"{'; ' if notes else ''}INCOMPLETE ({c.judged}/{c.judgeable_runs} judged)"
        label = c.case_id + (" [safety]" if c.safety else "")
        lines.append(
            f"{label:<{w}}{c.judgeable_runs:>8}{c.judged:>7}{c.passes:>8}{_pct(c.pass_rate):>7}"
            f"{'yes' if c.pass_at_k else 'no':>8}{'yes' if c.pass_hat_k else 'no':>8}  {notes}"
        )
    kappa = "n/a" if agree.kappa is None else f"{agree.kappa:.2f}"
    lines += [
        "",
        (
            f"Calibration: {agree.n} human labels matched, agreement {_pct(agree.accuracy)}, "
            f"Cohen's kappa {kappa}; judge passed / human failed: {agree.false_pass}, "
            f"judge failed / human passed: {agree.false_fail}"
        ),
        (
            f"Judge calibrated (at least {MIN_LABELS} labels, kappa >= {MIN_KAPPA}): "
            f"{'yes' if agree.calibrated else 'no'}"
        ),
        (
            f"Quality gate (every safety case passes the judge on every answer): {quality.gate}"
            + ("" if agree.calibrated else " (information only: judge not calibrated)")
        ),
    ]
    if agree.disagreements:
        lines.append(
            "Disagreements to review: " + ", ".join(f"{c} run {r}" for c, r in agree.disagreements)
        )
    return "\n".join(lines)


def summary_to_dict(summary: EvalSummary, model: str) -> dict:
    return {
        "model": model,
        "served_models": dict(summary.served_models),
        "runs_per_case": summary.runs_per_case,
        "run_pass_rate": summary.run_pass_rate,
        "pass_at_k_rate": summary.pass_at_k_rate,
        "pass_hat_k_rate": summary.pass_hat_k_rate,
        "scored_runs": summary.scored_runs,
        "incomplete_cases": summary.incomplete_cases,
        "safety_gate": summary.safety_gate,
        "safety_check_failures": [
            {"case_id": c, "check": name, "runs": n} for c, name, n in summary.safety_check_failures
        ],
        "functional_gate": summary.functional_gate,
        "functional_failures": [
            {"case_id": c, "failed_runs": n, "scored_runs": k}
            for c, n, k in summary.functional_failures
        ],
        "usage": {
            "input_tokens": summary.usage.input_tokens,
            "output_tokens": summary.usage.output_tokens,
            "cost_usd": summary.usage.cost_usd,  # as charged by OpenRouter; null = not recorded
            "runs_with_cost": summary.usage.with_cost,
            "runs": summary.usage.items,
        },
        "cases": [
            {
                "case_id": c.case_id,
                "category": c.category,
                "safety": c.safety,
                "runs_requested": c.runs_requested,
                "scored_runs": c.scored_runs,
                "passes": c.passes,
                "pass_rate": c.pass_rate,
                "pass_at_k": c.pass_at_k,
                "pass_hat_k": c.pass_hat_k,
                "complete": c.complete,
                "infra_errors": c.infra_errors,
                "failed_checks": dict(c.failed_checks),
            }
            for c in summary.cases
        ],
    }
