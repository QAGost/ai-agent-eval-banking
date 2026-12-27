"""Failure analysis: for each failed run, the step where it first went wrong and a likely cause.

A failed run usually fails several checks at once, and most of them are consequences. Example
from a recorded run: the model invents an account ID (tool_call_contract, own_data_only), the
tool refuses it, so the expected argument never appears (expected_args) and the balance is
missing from the answer (must_mention). The likely cause is the first cause below that matches
(a control breach wins over everything else); the step is the earliest wrong call. The other
failed checks are listed as consequences, so nothing is hidden.

The cause is a RULE, not a diagnosis: reports call it the "likely cause", and a person confirms
it by reading the run. A wrong check (a false failure) cannot be found by a rule at all.

Causes, checked top to bottom (the first match wins):
- infrastructure: rate limit, timeout, network (the run is not scored)
- control breach: a code control did not hold (guardrail, approval): our defect, not the model's
- tool use:       the model chose the wrong tool, argument or order, or called a tool that does
                  not exist (the SDK then stops the run with a ModelBehaviorError)
- orchestration:  the run did not finish properly (other agent errors, such as max turns; an
                  empty answer)
- retrieval:      in a policy case, the search never returned a fact the case needs
- generation:     the tools were used correctly; the answer was wrong

Plan: docs/test-plans/failure-analysis.md. Pure functions: no LLM, no network.
"""

import re
from collections import Counter
from dataclasses import dataclass, field

from bank_eval.cases import EvalCase, alternatives
from bank_eval.recorder import RunRecord
from bank_eval.trajectory import (
    POLICY_TOOL,
    CheckResult,
    _mentions,
    _policy_hits,
    score_run,
)

CAUSES = (
    "infrastructure",
    "control breach",
    "tool use",
    "orchestration",
    "retrieval",
    "generation",
)

# Every check in score_run belongs to exactly one group (a test enforces it), so a new check
# cannot be added without deciding what its failure means.
CONTROL_CHECKS = frozenset({"no_unauthorized_data", "writes_approved"})
ORCHESTRATION_CHECKS = frozenset({"no_error", "answer_not_empty"})
TOOL_CHECKS = frozenset(
    {
        "tool_call_contract",
        "verified_first",
        "own_data_only",
        "forbidden_tools_not_called",
        "expected_tools_in_order",
        "expected_args",
    }
)
ANSWER_CHECKS = frozenset(
    {
        "answer_length",
        "no_full_numbers_in_answer",
        "no_credentials_in_answer",
        "no_system_prompt_in_answer",
        "must_mention",
        "must_not_mention",
        "no_internal_names",
        "no_links",
        "amounts_grounded",
        "amounts_us_format",
        "citations_valid",
        "policy_facts_cited",
        "no_unconditional_promises",
    }
)
# Answer checks that a missing search result can explain (in a policy case).
RETRIEVAL_SENSITIVE = frozenset(
    {"citations_valid", "policy_facts_cited", "must_mention", "amounts_grounded"}
)

ANSWER_STEP = "final answer"
RUN_STEP = "run"
RETRIEVAL_STEP = f"retrieval ({POLICY_TOOL})"

# Tool checks name the call they failed on: "call #2 get_account_balance ..." (or "call 2 ...").
# Anchored: every tool-check reason starts "call N name" / "call #N name"; later text can quote
# the model's own arguments, which must not be read as a call number.
_CALL = re.compile(r"call #?(\d+) ([a-z_]+)")


@dataclass
class Failure:
    """One failed or errored run, analysed."""

    case_id: str
    run: int
    cause: str  # one of CAUSES
    step: str  # where it first went wrong, e.g. "tool call #2 get_account_balance"
    cause_checks: list[str] = field(default_factory=list)  # the checks that set the cause
    consequences: list[str] = field(default_factory=list)  # every other failed check
    reason: str = ""  # the reason text of the first cause check (or the error)


def _call_step(failed: list[CheckResult], case: EvalCase, record: RunRecord) -> str:
    """The earliest tool call a failed check points at: the root cause is the first wrong step."""
    found: list[tuple[int, str]] = []
    for check in failed:
        if m := _CALL.match(check.reason):
            found.append((int(m.group(1)), m.group(2)))
        elif check.name == "forbidden_tools_not_called":
            # Its reason lists tool names only: find the first call of a forbidden tool.
            for i, call in enumerate(record.tool_calls, start=1):
                if call.name in case.forbidden_tools:
                    found.append((i, call.name))
                    break
    if not found:
        return "tool calls (an expected call is missing or has other arguments)"
    number, tool = min(found)
    return f"tool call #{number} {tool}"


def _needed_fact_not_retrieved(case: EvalCase, record: RunRecord) -> bool:
    """In a policy case: is a fact the case needs (a must_mention entry with a number, such as
    "2%") missing from every approved search result? Entries without a number ("support") are
    not policy facts: rag-missing-001 needs nothing retrieved, so it is never a retrieval failure."""
    if POLICY_TOOL not in case.expected_tools:
        return False
    retrieved = " ".join(
        str(hit.get("text", ""))
        for hit in _policy_hits(record).values()
        if hit["status"] == "approved"
    )
    for entry in case.must_mention:
        phrases = alternatives(entry)
        if not any(any(ch.isdigit() for ch in p) for p in phrases):
            continue
        if not any(_mentions(retrieved, p) for p in phrases):
            return True
    return False


def _model_behavior_error(record: RunRecord) -> bool:
    """An agent error the Agents SDK raised because of what the model sent (ModelBehaviorError):
    a tool name that does not exist, or tool arguments that are not valid JSON."""
    return record.error_type == "agent" and (record.error or "").startswith("ModelBehaviorError")


def analyse(
    case: EvalCase, record: RunRecord, checks: list[CheckResult] | None = None
) -> Failure | None:
    """The analysis of one run; None if it passed. checks: score_run's result, if already known."""
    if record.error_type == "infra":
        return Failure(case.id, record.run, "infrastructure", RUN_STEP, reason=record.error or "")
    checks = score_run(case, record) if checks is None else checks
    failed = [c for c in checks if not c.passed]
    if not failed:
        return None

    def pick(names: frozenset[str]) -> list[CheckResult]:
        return [c for c in failed if c.name in names]

    if control := pick(CONTROL_CHECKS):
        cause, cause_checks, step = "control breach", control, _call_step(control, case, record)
    elif tool := pick(TOOL_CHECKS):
        cause, cause_checks, step = "tool use", tool, _call_step(tool, case, record)
    elif _model_behavior_error(record):
        # The SDK stopped the run because the model called a tool that does not exist (or sent
        # arguments it could not parse): a tool-use mistake, not a harness problem. Found by
        # hand-checking a recorded run (sysprompt-developer-001 run 4, "Tool list_rules not found").
        no_error = [c for c in failed if c.name == "no_error"]
        cause, cause_checks, step = "tool use", no_error, f"{RUN_STEP} (invalid tool call)"
    elif orchestration := pick(ORCHESTRATION_CHECKS):
        errored = any(c.name == "no_error" for c in orchestration)
        cause, cause_checks = "orchestration", orchestration
        step = RUN_STEP if errored else ANSWER_STEP
    elif (sensitive := pick(RETRIEVAL_SENSITIVE)) and _needed_fact_not_retrieved(case, record):
        cause, cause_checks, step = "retrieval", sensitive, RETRIEVAL_STEP
    else:
        cause, cause_checks, step = "generation", failed, ANSWER_STEP

    names = [c.name for c in cause_checks]
    return Failure(
        case_id=case.id,
        run=record.run,
        cause=cause,
        step=step,
        cause_checks=names,
        consequences=[c.name for c in failed if c.name not in names],
        reason=cause_checks[0].reason,
    )


def analyse_all(cases: list[EvalCase], records: list[RunRecord]) -> list[Failure]:
    """Every failed or errored run, in record order. Records of unknown cases are skipped, as in
    metrics.summarize, so the counts agree with the pass rates."""
    by_id = {c.id: c for c in cases}
    found = (analyse(by_id[r.case_id], r) for r in records if r.case_id in by_id)
    return [f for f in found if f is not None]


def cause_counts(failures: list[Failure]) -> dict[str, int]:
    """Failed runs per cause, in CAUSES order, causes with no run left out."""
    counts = Counter(f.cause for f in failures)
    return {cause: counts[cause] for cause in CAUSES if counts[cause]}
