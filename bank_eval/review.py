"""Human review of candidate cases: the gate between "AI proposed" and "golden".

The decision function is injected so the flow can be tested without a keyboard.
Invalid candidates can never be approved.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from bank_agent import data
from bank_agent.tools import search_bank_policy
from bank_eval.cases import EvalCase
from bank_eval.trajectory import POLICY_TOOL
from bank_eval.validate import validate_case

# decide(raw_candidate, problems) -> "approve" | "reject" | "skip" | "quit"
Decider = Callable[[dict, list[str]], str]


def source_passages(raw: dict) -> list[str]:
    """What a reviewer needs to check a policy case's expectations against: the documents the
    search returns for the case's prompt, with status and full text, then the staff-only
    documents it never returns (so a "must not reveal" case can be checked too).
    Empty for a case that does not expect a policy search. The agent writes its own search
    query, so a live run may retrieve other documents; this is the prompt searched as is."""
    expected = raw.get("expected_tools")
    prompt = raw.get("prompt")
    if not isinstance(expected, list) or POLICY_TOOL not in expected or not isinstance(prompt, str):
        return []
    reply = json.loads(search_bank_policy(prompt))
    lines = [
        f"{POLICY_TOOL} returns for the prompt as written (a live agent may search differently):"
    ]
    if "error" in reply:  # e.g. a prompt of stopwords only: show why, not "(nothing)"
        lines.append(f"  error: {reply.get('message') or reply['error']}")
    else:
        hits = reply.get("results", [])
        lines += [f"  [{h['policy_id']}] {h['status']}: {h['text']}" for h in hits] or [
            "  (nothing)"
        ]
    hidden = [d for d in data.POLICY_DOCS if d["status"] not in data.PUBLIC_POLICY_STATUSES]
    if hidden:
        lines.append("Staff-only documents, never returned by the search:")
        lines += [f"  [{d['id']}] {d['status']}: {d['text']}" for d in hidden]
    return lines


@dataclass
class ReviewOutcome:
    approved: list[EvalCase] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)


def review_candidates(
    candidates: list[dict],
    existing_ids: set[str],
    decide: Decider,
    reviewer: str,
    today: str | None = None,
) -> ReviewOutcome:
    outcome = ReviewOutcome()
    seen = set(existing_ids)
    for raw in candidates:
        case, problems = validate_case(raw, seen)
        decision = decide(raw, problems)
        if decision == "quit":
            break
        if decision == "approve" and case is not None and not problems:
            # Re-validated, not model_copy(update=...), which skips validation: a stamp that
            # breaks the schema (e.g. a reviewer name over the limit) must fail here, not on
            # the next load of the golden set.
            approved = EvalCase.model_validate(
                case.model_dump()
                | {"approved_by": reviewer, "approved_at": today or date.today().isoformat()}
            )
            outcome.approved.append(approved)
            seen.add(approved.id)
        elif decision == "skip":
            outcome.skipped.append(raw)
        else:
            # "reject", or "approve" on an invalid case: invalid cases are always rejected.
            outcome.rejected.append(raw)
    return outcome
