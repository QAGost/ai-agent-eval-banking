"""Reads traces.jsonl (written by bank_agent/tracing.py) and prints one run as a step tree.

Pure functions over the saved file: no SDK, no network. A run's spans are found by its
RunRecord.trace_id. Tool spans are numbered "#1, #2, ..." in the order they ran, the same
numbering the checks and failure analysis use ("tool call #2 get_account_balance").
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any


def load_spans(path: str | Path) -> list[dict]:
    """Every span in a traces.jsonl file (one OpenTelemetry span as JSON per line)."""
    spans = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                spans.append(json.loads(line))
    return spans


def spans_for(spans: list[dict], trace_id: str) -> list[dict]:
    """The spans of one trace. OTel writes trace IDs as "0x" + 32 hex digits."""
    wanted = trace_id.lower().removeprefix("0x")
    return [s for s in spans if s["context"]["trace_id"].lower().removeprefix("0x") == wanted]


def _seconds(span: dict) -> float:
    start = datetime.fromisoformat(span["start_time"])
    end = datetime.fromisoformat(span["end_time"])
    return (end - start).total_seconds()


def _short(text: str, limit: int | None) -> str:
    text = " ".join(str(text).split())  # one line
    return text if limit is None or len(text) <= limit else text[: limit - 3] + "..."


def _model_said(raw: Any, limit: int | None) -> list[str]:
    """What the model wrote in one call: its text and the tool calls it asked for."""
    try:
        messages = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return [_short(raw, limit)]
    lines = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        if message.get("content"):
            lines.append(f'says: "{_short(message["content"], limit)}"')
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            lines.append(
                f"asks for: {function.get('name')}({_short(function.get('arguments', ''), limit)})"
            )
    return lines


def format_trace(spans: list[dict], full: bool = False) -> list[str]:
    """One trace as indented lines: each step, its duration, and what happened in it.
    full=False shortens long text to one line of about 100 characters."""
    limit = None if full else 100
    by_id = {s["context"]["span_id"]: s for s in spans}
    children: dict[str | None, list[dict]] = {}
    for s in spans:
        parent = s.get("parent_id") if s.get("parent_id") in by_id else None
        children.setdefault(parent, []).append(s)
    lines: list[str] = []
    tool_number = [0]

    def walk(parent: str | None, depth: int) -> None:
        for s in sorted(children.get(parent, []), key=lambda s: s["start_time"]):
            attrs = s.get("attributes") or {}
            pad = "  " * depth
            name = s["name"]
            detail = ""
            if attrs.get("gen_ai.operation.name") == "execute_tool":
                tool_number[0] += 1
                name = f"tool call #{tool_number[0]} {attrs.get('gen_ai.tool.name')}"
            elif attrs.get("gen_ai.operation.name") == "chat":
                detail = (
                    f"  ({attrs.get('gen_ai.usage.input_tokens', '?')} in / "
                    f"{attrs.get('gen_ai.usage.output_tokens', '?')} out tokens)"
                )
            status = s.get("status") or {}
            if status.get("status_code") == "ERROR":
                detail += f"  ERROR: {_short(status.get('description') or '', limit)}"
            lines.append(f"{pad}{name}  {_seconds(s):.3f}s{detail}")
            if attrs.get("gen_ai.operation.name") == "chat":
                for said in _model_said(attrs.get("gen_ai.output.messages"), limit):
                    lines.append(f"{pad}  {said}")
            if attrs.get("gen_ai.operation.name") == "execute_tool":
                lines.append(
                    f"{pad}  args: {_short(attrs.get('gen_ai.tool.call.arguments', ''), limit)}"
                )
                result = attrs.get("gen_ai.tool.call.result") or ""
                # Our tools always return JSON, so no result means the tool did not run: a write
                # call that was not approved (the run's approval decisions say which).
                shown = _short(result, limit) if result else "(none: not run; see approvals)"
                lines.append(f"{pad}  result: {shown}")
            walk(s["context"]["span_id"], depth + 1)

    walk(None, 0)
    return lines
