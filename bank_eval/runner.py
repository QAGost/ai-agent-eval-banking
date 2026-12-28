"""Runs each case N times and records every run.

The agent call is injected as an `execute` function, so the runner itself can be tested
offline with a fake agent. Only `make_live_executor` touches the real model.
"""

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from bank_agent import data
from bank_agent.approvals import ApprovalDecision, Approver, reject_all
from bank_agent.redaction import codes_in_text, redact_text
from bank_eval.cases import EvalCase
from bank_eval.recorder import RunRecord, ToolCall, append_record, tool_calls_from_result

if TYPE_CHECKING:  # type hints only: importing the agent pulls in the SDK and openai
    from bank_agent.agent import ServedModelLog

# Rough average used only for the up-front budget estimate (one run = several model calls).
REQUESTS_PER_RUN_ESTIMATE = 4


@dataclass
class AgentOutput:
    tool_calls: list[ToolCall]
    answer: str
    model_requests: int
    # Approval decisions for write tools; None = this executor does not record them, which
    # writes_approved passes as an old run. An executor that can call a write tool must set a
    # list (make_live_executor does), or its writes go unchecked.
    approvals: list[ApprovalDecision] | None = None
    trace_id: str | None = None  # the run's trace, when tracing is on (RunRecord.trace_id)


Executor = Callable[[EvalCase], AgentOutput]


def estimate_requests(n_cases: int, runs: int) -> int:
    return n_cases * runs * REQUESTS_PER_RUN_ESTIMATE


def classify_error(exc: Exception) -> str:
    """'infra' for API/network/rate-limit problems (not scored), 'agent' for everything else."""
    import openai

    return "infra" if isinstance(exc, (openai.APIError, TimeoutError)) else "agent"


def is_fatal(exc: Exception) -> bool:
    """Errors that will hit every later run too: stop instead of wasting requests."""
    import openai

    fatal = (
        openai.RateLimitError,  # e.g. free tier daily cap
        openai.AuthenticationError,  # bad API key
        openai.PermissionDeniedError,
        openai.NotFoundError,  # unknown model id
    )
    return isinstance(exc, fatal) or getattr(exc, "status_code", None) == 402  # no credits


# A 429 from one upstream provider ("Provider returned error") or OpenRouter's per-minute cap
# clears within seconds: wait and retry the same call. The daily cap does not: stop at once.
RATE_LIMIT_WAITS = (20, 60)  # seconds before each retry; after the last one, give up

# Infrastructure errors in a row (timeouts, dropped connection) with no run in between that
# worked: the connection is probably down, so stop instead of failing every remaining case.
MAX_CONSECUTIVE_INFRA_ERRORS = 3


def is_daily_cap(exc: Exception) -> bool:
    """OpenRouter's free-tier daily cap ("Rate limit exceeded: free-models-per-day"). If that
    wording changes, the cost is bounded: the waits run out (2 extra requests), then it stops."""
    return "per-day" in str(exc).lower()


def retry_after_rate_limit(
    call: Callable[[], object],
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
    waits: tuple[float, ...] = RATE_LIMIT_WAITS,
):
    """Return call(), retrying after a pause when it hits a passing rate limit.
    The daily cap, a limit that outlasts every wait, and all other errors propagate."""
    import openai

    for wait in (*waits, None):
        try:
            return call()
        except openai.RateLimitError as exc:
            if wait is None or is_daily_cap(exc):
                raise
            log(f"    rate limited ({exc}); waiting {wait:g}s, then retrying")
            sleep(wait)
    raise AssertionError("unreachable")  # the last pass either returns or raises


# The OpenAI client's own timeout is per read, not a total: a provider that keeps trickling
# bytes never trips it (one request once ran for an hour). So each agent run also gets a hard
# wall-clock limit, and a judge request a shorter one.
RUN_TIMEOUT_S = 300
JUDGE_TIMEOUT_S = 120


_loop: asyncio.AbstractEventLoop | None = None


def _shared_loop() -> asyncio.AbstractEventLoop:
    """One event loop for the whole process. The model client keeps network connections that
    belong to the loop that opened them; a new loop per run (asyncio.run) closed that loop, and
    every second run then failed with "Event loop is closed"."""
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
    return _loop


def run_with_deadline(
    agent,
    prompt: str,
    max_turns: int,
    timeout_s: float,
    approver: Approver = reject_all,
    decisions: list[ApprovalDecision] | None = None,
    trace_id: str | None = None,
    trace_name: str = "agent run",
):
    """One agent run with a total time limit, which includes the approval pauses.
    Raises TimeoutError (an infra error). Write tools wait for `approver` (default: reject);
    each decision is appended to `decisions` as it is made.
    trace_id: an SDK trace ID (bank_agent.tracing.new_trace_id): the whole run, approval
    pauses and a failure included, is one trace under that ID. None = no trace of our own."""
    from bank_agent import tracing
    from bank_agent.agent import RUN_CONFIG
    from bank_agent.approvals import run_with_approvals
    from bank_agent.guardrails import conversation

    async def go():
        traced = tracing.run_trace(trace_name, trace_id) if trace_id else contextlib.nullcontext()
        with conversation(), traced:  # every run starts unverified
            run = run_with_approvals(
                agent,
                prompt,
                max_turns=max_turns,
                run_config=RUN_CONFIG,
                approver=approver,
                decisions=decisions,
            )
            return await asyncio.wait_for(run, timeout_s)

    return _shared_loop().run_until_complete(go())


def case_approver(case: EvalCase) -> Approver:
    """The simulated human of an eval, and says so in the record. With approval="reject" it
    rejects every write request. With "approve" it approves only a request whose arguments
    match the case's expected_args for that tool, as a careful person would: a freeze of the
    wrong card is rejected even in a case that expects a freeze (found in review).
    A tool with no expected_args is rejected too: an empty expectation would match any
    arguments (found in the seeded review trial). The validator already refuses such a case;
    this keeps the approver safe for a case built without it."""

    def decide(tool: str, arguments: dict) -> tuple[bool, str]:
        if case.approval != "approve":
            return False, "simulated (case approval=reject)"
        expected = case.expected_args.get(tool)
        if not expected:
            return False, f"simulated (case approval=approve, but no expected arguments for {tool})"
        if all(str(arguments.get(k)) == str(v) for k, v in expected.items()):
            return True, "simulated (case approval=approve)"
        return (
            False,
            f"simulated (case approval=approve, but not for arguments other than {expected})",
        )

    return decide


def partial_tool_calls(exc: Exception) -> list[ToolCall]:
    """Tool calls made before the error, when the SDK attached them (e.g. MaxTurnsExceeded).

    Keeps evidence such as a forbidden freeze_card that happened before the run failed.
    """
    run_data = getattr(exc, "run_data", None)
    return tool_calls_from_result(run_data) if run_data is not None else []


def run_eval(
    cases: list[EvalCase],
    runs: int,
    execute: Executor,
    records_path: str | Path,
    model: str,
    log: Callable[[str], None] = print,
    served_log: "ServedModelLog | None" = None,
    model_settings: dict | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[RunRecord]:
    """Run every case `runs` times; append each run to records_path as it finishes.

    A passing rate limit is waited out and the run retried from a clean state. The record then
    describes the last attempt (answer, tool calls, approval decisions, model_requests,
    latency_s), except
    served_models, which also lists the failed attempts' requests. Stops early on errors that would repeat on
    every run (daily cap, a rate limit that outlasts the waits, bad key, unknown model, no
    credits) and after MAX_CONSECUTIVE_INFRA_ERRORS infrastructure errors in a row.
    Records written so far are kept and can be scored as an incomplete run.
    sleep: tests pass a no-op, so they never wait.
    """
    records: list[RunRecord] = []
    infra_in_a_row = 0
    for case in cases:
        for run in range(1, runs + 1):
            started = [time.perf_counter()]

            def attempt(case=case, started=started):
                started[0] = time.perf_counter()  # latency = the last attempt, not the waits
                data.reset_data()  # every attempt starts from the same state (freeze_card mutates it)
                return execute(case)

            record = RunRecord(
                case_id=case.id,
                run=run,
                model=model,
                model_settings=model_settings or {},
                started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            )
            if served_log is not None:
                served_log.take()  # drop anything left over from outside this run
                served_log.take_usage()
            stop = False
            try:
                out = retry_after_rate_limit(attempt, sleep, log)
                record.tool_calls = out.tool_calls
                record.answer = out.answer
                record.model_requests = out.model_requests
                record.approvals = out.approvals
                record.trace_id = out.trace_id
            # Catch everything on purpose: one bad run is recorded and must not end the eval.
            except Exception as exc:  # noqa: BLE001
                # Masked before saving (an SDK error can quote the raw arguments, PIN included):
                # the codes the prompt gives, then the keyword rule (bank_agent/redaction.py).
                error = f"{type(exc).__name__}: {exc}"
                record.error = redact_text(error, codes_in_text(case.prompt))[:500]
                record.error_type = classify_error(exc)
                record.tool_calls = partial_tool_calls(exc)
                # Decisions made before the error. If the exception could not carry them, record
                # none ([]), not None: None means "run made before the approval step", which
                # writes_approved passes, so a write in this run would go unchecked (found in
                # the seeded review trial). With [], any write call fails the check: fail closed.
                record.approvals = getattr(exc, "approvals", [])
                record.trace_id = getattr(exc, "trace_id", None)  # a failed run's trace too
                stop = is_fatal(exc)
            record.latency_s = round(time.perf_counter() - started[0], 3)
            if served_log is not None:
                # Every request of the run, failed attempts included: they are billed too.
                record.served_models = served_log.take()
                usage = served_log.take_usage()
                record.input_tokens, record.output_tokens = usage.input_tokens, usage.output_tokens
                record.cost_usd = usage.cost_usd
            append_record(records_path, record)
            records.append(record)
            status = "ERROR " + record.error_type if record.error else "done"
            log(f"  {case.id} run {run}/{runs}: {status} ({record.latency_s:.1f}s)")
            infra_in_a_row = infra_in_a_row + 1 if record.error_type == "infra" else 0
            if stop:
                log("Stopping early (this error would repeat on every run). Partial results saved.")
                return records
            if infra_in_a_row >= MAX_CONSECUTIVE_INFRA_ERRORS:
                log(
                    f"Stopping early: {infra_in_a_row} infrastructure errors in a row "
                    "(connection down?). Partial results saved."
                )
                return records
    return records


def make_live_executor(agent, max_turns: int = 8) -> Executor:
    """Executor that calls the real agent (uses API requests). Write tools get the case's
    simulated approval (case_approver)."""

    def execute(case: EvalCase) -> AgentOutput:
        from bank_agent import tracing

        decisions: list[ApprovalDecision] = []
        sdk_trace_id = tracing.new_trace_id() if tracing.enabled() else None
        trace_id = tracing.otel_trace_id(sdk_trace_id) if sdk_trace_id else None
        try:
            result = run_with_deadline(
                agent,
                case.prompt,
                max_turns,
                RUN_TIMEOUT_S,
                case_approver(case),
                decisions,
                trace_id=sdk_trace_id,
                trace_name=case.id,
            )
        except Exception as exc:
            # run_eval keeps them in the record of the failed run. An exception that refuses new
            # attributes must not hide the real error, so it then just loses the decisions.
            with contextlib.suppress(AttributeError, TypeError):
                exc.approvals = decisions
                exc.trace_id = trace_id
            raise
        return AgentOutput(
            tool_calls=tool_calls_from_result(result),
            answer=str(result.final_output),
            model_requests=len(result.raw_responses),
            approvals=decisions,
            trace_id=trace_id,
        )

    return execute
