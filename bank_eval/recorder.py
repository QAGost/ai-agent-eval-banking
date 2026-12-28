"""Run records: everything we need to score (and re-score) one agent run later.

CLAUDE.md requires recording every run: case id, run number, tool calls, answer,
latency and errors; tokens, cost and approval decisions are recorded too. Records are written as JSONL so results
can be compared over time.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from bank_agent.approvals import ApprovalDecision
from bank_agent.redaction import mask_credentials, raw_codes, redact_text

# Records are re-scored long after they were written: a renamed or misspelled field must fail
# loudly on load, not be dropped silently (and then read as its default).
_CLOSED = ConfigDict(extra="forbid")


class ToolCall(BaseModel):
    """One tool call. The PIN is masked as soon as a call is created OR loaded, so no record,
    report, DeepEval case or judge prompt ever holds it: "7390" is kept as "####" (R24;
    docs/test-plans/mask-pin-in-records.md). Records made before this are masked on load."""

    model_config = _CLOSED
    name: str
    arguments: dict[str, Any]
    output: str | None = None  # the tool's JSON string result, if one was returned

    @field_validator("arguments")
    @classmethod
    def _mask_pin(cls, arguments: dict[str, Any]) -> dict[str, Any]:
        return mask_credentials(arguments)


class RunRecord(BaseModel):
    model_config = _CLOSED
    case_id: str
    run: int  # 1-based run number within the case
    model: str  # the configured AGENT_MODEL
    started_at: str
    # Model id + sampling settings used (temperature, top_p, max_tokens, seed, provider).
    # Empty in records made before settings were recorded.
    model_settings: dict[str, Any] = {}
    # What OpenRouter reports as having served each request in this run (in order),
    # as "model via provider" when the provider is reported.
    served_models: list[str] = []
    tool_calls: list[ToolCall] = []
    # Every approval decision for a write tool (bank_agent/approvals.py), in order. None = not
    # recorded (runs made before approvals existed), which is not the same as [] (none asked).
    approvals: list[ApprovalDecision] | None = None
    answer: str | None = None
    latency_s: float = 0.0
    model_requests: int = 0
    # Tokens and cost OpenRouter reported for every request in this run, failed attempts
    # included (they are billed too). cost_usd None = not recorded (runs made before this was
    # tracked), which is not the same as 0.0 (a free model).
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    # The run's trace in traces.jsonl / an OTLP viewer such as Jaeger (32 hex, the OTel trace
    # ID; bank_agent/tracing.py). None = tracing was off, or a run recorded before it existed.
    trace_id: str | None = None
    error: str | None = None
    # "infra" = API/network/rate-limit problem: the run is NOT scored (not the agent's fault).
    # "agent" = the agent itself failed (e.g. hit max_turns): counts as a failed run.
    error_type: Literal["infra", "agent"] | None = None

    @model_validator(mode="before")
    @classmethod
    def _mask_pin_in_error(cls, data: Any) -> Any:
        # An SDK error can quote the raw tool arguments, PIN included. Redacted here, before
        # ToolCall masks the arguments, so an old record's raw codes are still known; then the
        # keyword rule. (The runner sets error after construction, so it redacts it itself.)
        if isinstance(data, dict) and isinstance(data.get("error"), str):
            codes = raw_codes(data.get("tool_calls"))
            data = data | {"error": redact_text(data["error"], codes)}
        return data


def _parse_args(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {"_raw": raw}
    except json.JSONDecodeError:
        return {"_raw": raw}  # keep malformed arguments visible instead of crashing


def _call_id(raw_item: Any) -> str | None:
    if isinstance(raw_item, dict):
        return raw_item.get("call_id")
    return getattr(raw_item, "call_id", None)


def tool_calls_from_result(result: Any) -> list[ToolCall]:
    """Extract tool calls and their outputs from an Agents SDK RunResult."""
    from agents import ToolCallItem, ToolCallOutputItem  # imported here: SDK only needed live

    calls: list[ToolCall] = []
    by_id: dict[str, ToolCall] = {}
    for item in result.new_items:
        if isinstance(item, ToolCallItem):
            raw = item.raw_item
            call = ToolCall(name=raw.name, arguments=_parse_args(raw.arguments))
            calls.append(call)
            if (cid := _call_id(raw)) is not None:
                by_id[cid] = call
        elif isinstance(item, ToolCallOutputItem):
            call = by_id.get(_call_id(item.raw_item))
            if call is not None:
                call.output = str(item.output)
    return calls


def append_record(path: str | Path, record: RunRecord) -> None:
    """Append one run immediately, so a crash or rate limit never loses earlier runs."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(record.model_dump_json() + "\n")


def load_records(path: str | Path) -> list[RunRecord]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [RunRecord.model_validate_json(line) for line in lines if line.strip()]


@dataclass
class UsageTotal:
    """Tokens and cost added up over run records or judgments.

    cost_usd is the sum of the costs OpenRouter reported, None if no item reported one.
    with_cost / items says how complete that sum is: a folder mixing runs made before and after
    cost tracking shows "cost from 3 of 5 runs" instead of a silently low total.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    with_cost: int = 0
    items: int = 0


def total_usage(items: Iterable[Any]) -> UsageTotal:
    """Sum input_tokens / output_tokens / cost_usd over RunRecords or Judgments."""
    total = UsageTotal()
    for item in items:
        total.items += 1
        total.input_tokens += item.input_tokens
        total.output_tokens += item.output_tokens
        if item.cost_usd is not None:
            total.with_cost += 1
            total.cost_usd = (total.cost_usd or 0.0) + item.cost_usd
    return total
