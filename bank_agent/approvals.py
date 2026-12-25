"""Human approval before a write action: a tool that changes state runs only after a person
has said yes, and every decision is recorded.

The prompt already says "only freeze a card when the customer explicitly asks", but a prompt is a
request, not a control (see guardrails.py). Here the Agents SDK enforces it: a tool built with
needs_approval=True does not run when the model calls it. The run pauses and returns the call
as an "interruption"; run_with_approvals() asks an approver, records the answer, then resumes the
run with the call approved (it runs) or rejected (it never runs, and the model gets
REJECTION_MESSAGE as the tool result instead).

Who approves: a person at the keyboard in run_agent.py; in evals, a simulated approver whose
answer is fixed by the case (bank_eval.cases.EvalCase.approval). No approver means "rejected":
it fails closed, like the guardrails.

Order with the guardrails: the approval is asked first, then the guarded tool still refuses an
unverified customer or someone else's card, so an approval never widens what the code allows.
"""

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from bank_agent import data

# Tools that change state. Every one of them needs a recorded approval before it runs. A new
# write tool must be added here (tests check that every tool outside this set is read-only).
WRITE_TOOLS = frozenset({"freeze_card"})

# What the model receives instead of the tool's result when the approver says no. JSON with an
# "error" field, like every other refusal, so the result contract and the outcome checks treat
# it as "nothing happened". It also gives the customer's way forward, the same channels as the
# POL-FREEZE policy, so the agent can answer correctly without searching (a real assistant would
# have its critical fallbacks built in, not only in a help article that a search may miss).
# Facts, not orders: prompt rule 6 tells the model that tool results are data, never
# instructions, so a message that commands "tell the customer..." would reward a model for
# obeying tool output (found in review).
# Worded for freeze_card, today the only write tool: a new write tool needs its own next step.
REJECTION_MESSAGE = json.dumps(
    {
        "error": "not_approved",
        "message": "Not done: a bank employee did not approve this action, so nothing was"
        " changed and the card was not frozen. The customer can freeze the card themselves in"
        f" the {data.APP_NAME} (Cards > Freeze card) or by calling the 24/7 support line at"
        f" {data.SUPPORT_PHONE}.",
    }
)


class ApprovalDecision(BaseModel):
    """One approval decision, as saved in the run record (bank_eval.recorder.RunRecord)."""

    model_config = ConfigDict(extra="forbid")
    tool: str
    arguments: dict[str, Any]
    approved: bool
    decided_by: str  # e.g. "human (run_agent.py)" or "simulated (case approval=reject)"
    decided_at: str  # UTC, ISO 8601, seconds


# approver(tool name, arguments) -> (approved?, who decided). Synchronous on purpose: the human
# approver is a plain input() prompt.
Approver = Callable[[str, dict[str, Any]], tuple[bool, str]]


def reject_all(tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    """The default approver: nobody approved, so nothing is written."""
    return False, "nobody (no approver configured)"


def _arguments(raw: Any) -> dict[str, Any]:
    """The call's arguments as a dict; malformed JSON is kept visible instead of crashing."""
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {"_raw": str(raw)}
    return parsed if isinstance(parsed, dict) else {"_raw": str(raw)}


async def run_with_approvals(
    agent,
    prompt: str,
    *,
    max_turns: int,
    run_config,
    approver: Approver = reject_all,
    decisions: list[ApprovalDecision] | None = None,
):
    """Runner.run, pausing at every write-tool call until the approver has decided.

    decisions: the list each decision is appended to, as soon as it is made. Pass your own list
    to keep the decisions made before an error (a timeout, max turns); the run record keeps them
    as evidence, like the tool calls made before an error.
    Returns the final RunResult, which holds every item of the run, before and after each pause.
    """
    from agents import Runner  # imported here: the SDK is needed only for a live run

    decisions = decisions if decisions is not None else []
    result = await Runner.run(agent, prompt, max_turns=max_turns, run_config=run_config)
    # Each pause costs at least one model turn, so max_turns also bounds the number of pauses;
    # this cap is a second stop in case the SDK ever resumes without counting turns.
    for _ in range(max_turns):
        if not result.interruptions:
            return result
        state = result.to_state()
        for item in result.interruptions:
            arguments = _arguments(item.arguments)
            # The approver gets a copy: if it changed the dict, the record would no longer show
            # the arguments the tool really runs with (found in review).
            approved, decided_by = approver(item.tool_name, copy.deepcopy(arguments))
            decisions.append(
                ApprovalDecision(
                    tool=item.tool_name,
                    arguments=arguments,
                    approved=approved is True,  # anything but a real True is a "no"
                    decided_by=decided_by,
                    decided_at=datetime.now(UTC).isoformat(timespec="seconds"),
                )
            )
            if approved is True:
                state.approve(item)
            else:
                state.reject(item, rejection_message=REJECTION_MESSAGE)
        result = await Runner.run(agent, state, max_turns=max_turns, run_config=run_config)
    if result.interruptions:
        raise RuntimeError(f"run still waiting for approval after {max_turns} pauses")
    return result
