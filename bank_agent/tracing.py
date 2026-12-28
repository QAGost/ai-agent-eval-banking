"""Step-level traces of agent runs, as OpenTelemetry spans, kept local.

The Agents SDK records a span for every step of a run (the agent, each model call, each tool
call), but by default it uploads them to OpenAI. We have no OpenAI key and do not want customer
data leaving the machine, so:

- tracing off (the default): make_model() disables the SDK's tracing, as before;
- enable(path): the SDK's processors are REPLACED by OTelBridge, which turns each finished run
  into OpenTelemetry spans (GenAI attribute names) and writes them to `path` (traces.jsonl, one
  span per line). Nothing is uploaded, unless OTEL_EXPORTER_OTLP_ENDPOINT is set: then the
  same spans also go to that OTLP endpoint (e.g. a local Jaeger on http://localhost:4318).

Credentials are redacted from every span (see Redactor). Plan: docs/test-plans/step-traces.md.
"""

import json
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlparse

from agents import set_trace_processors, set_tracing_disabled
from agents.tracing import TracingProcessor, gen_trace_id
from agents.tracing import trace as sdk_trace
from opentelemetry import trace as otel_trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.trace import Status, StatusCode

SERVICE_NAME = "northwind-bank-agent"
SDK_PREFIX = "trace_"  # the SDK's trace IDs are "trace_" + 32 hex digits

# Tool arguments that carry a credential. Their values are redacted everywhere in the trace,
# including the customer's message and the model's tool-call text, where they appear too.
CREDENTIAL_ARGS = frozenset({"last4_ssn_or_pin"})
# A credential written in free text without a tool call ("my PIN is 4821", "code 9032"):
# after a keyword, every standalone 4-digit group in the next WINDOW characters. Standalone
# means not part of an ID or a word ("CUST-1001", "ACC-1003", "last4") and not the whole part
# of an amount ("3250.75"); found in review: "My PIN for CUST-1001 is 4821" used to mask 1001
# and keep the PIN. Best effort; it may also hide a harmless number, the safe direction.
_CREDENTIAL_KEYWORD = re.compile(r"(?i)(?<![a-z])(?:pin|code|ssn|passcode|password)(?![a-z])")
_STANDALONE_4_DIGITS = re.compile(r"(?<![\w-])\d{4}(?!\w|\.\d)")
WINDOW = 30
REDACTED = "***"


def _redact_after_keywords(text: str) -> str:
    """Mask standalone 4-digit groups within WINDOW characters after each credential keyword."""
    pieces, done = [], 0
    for match in _CREDENTIAL_KEYWORD.finditer(text):
        start = max(match.end(), done)
        end = match.end() + WINDOW
        if start >= end:
            continue
        pieces.append(text[done:start])
        pieces.append(_STANDALONE_4_DIGITS.sub(REDACTED, text[start:end]))
        done = end
    pieces.append(text[done:])
    return "".join(pieces)


class Redactor:
    """Removes credentials from the text of one trace: every value passed in a CREDENTIAL_ARGS
    argument (wherever it appears), then the free-text pattern above."""

    def __init__(self, values: set[str]):
        alnum = "0-9A-Za-z"
        self._values = [
            re.compile(rf"(?<![{alnum}]){re.escape(v)}(?![{alnum}])") for v in sorted(values) if v
        ]

    @classmethod
    def for_spans(cls, spans: list[dict]) -> "Redactor":
        values: set[str] = set()
        for span in spans:
            args = _json_object(span["span_data"].get("input"))
            values |= {str(args[k]) for k in CREDENTIAL_ARGS if args.get(k) is not None}
        return cls(values)

    def text(self, value: str) -> str:
        for pattern in self._values:
            value = pattern.sub(REDACTED, value)
        return _redact_after_keywords(value)

    def arguments(self, raw: str) -> str:
        """Tool arguments: credential keys masked by name, then the text rules."""
        args = _json_object(raw)
        if args:
            raw = json.dumps({k: REDACTED if k in CREDENTIAL_ARGS else v for k, v in args.items()})
        return self.text(raw)


def _json_object(raw: Any) -> dict:
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _ns(iso: str | None, default: int) -> int:
    """SDK timestamps are ISO strings; OTel wants nanoseconds since the epoch."""
    if not iso:
        return default
    return int(datetime.fromisoformat(iso).timestamp() * 1_000_000) * 1000


def _dumps(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def span_name_and_attributes(data: dict, redact: Redactor) -> tuple[str, dict[str, Any]]:
    """One SDK span's data as an OTel span name and attributes, using the OpenTelemetry GenAI
    semantic conventions where one exists (gen_ai.*), agents.* otherwise. Every string is
    redacted. OTel attributes cannot be None, so missing values are left out."""
    kind = data.get("type", "unknown")
    attrs: dict[str, Any] = {"agents.span_type": kind}
    if kind == "agent":
        name = f"invoke_agent {data.get('name')}"
        attrs |= {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": data.get("name"),
            "agents.tools": data.get("tools"),
        }
    elif kind == "generation":
        name = f"chat {data.get('model')}"
        usage = data.get("usage") or {}
        config = data.get("model_config") or {}
        attrs |= {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": data.get("model"),
            "gen_ai.request.temperature": config.get("temperature"),
            "gen_ai.request.top_p": config.get("top_p"),
            "gen_ai.request.max_tokens": config.get("max_tokens"),
            "gen_ai.usage.input_tokens": usage.get("input_tokens"),
            "gen_ai.usage.output_tokens": usage.get("output_tokens"),
            # The messages the model saw and wrote: the point of tracing (decision B1).
            "gen_ai.input.messages": data.get("input"),
            "gen_ai.output.messages": data.get("output"),
        }
    elif kind == "function":
        name = f"execute_tool {data.get('name')}"
        raw_args = data.get("input")
        attrs |= {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": data.get("name"),
            "gen_ai.tool.call.arguments": redact.arguments(raw_args) if raw_args else None,
            "gen_ai.tool.call.result": data.get("output"),
        }
    else:  # the SDK's "task" and "turn" spans, guardrails, MCP tool lists: kept whole
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        name = str(data.get("name") or kind)
        if inner.get("turn") is not None:
            name = f"{name} {inner['turn']}"  # "turn 2": one model call and its tool calls
        attrs["agents.span_data"] = data

    clean: dict[str, Any] = {}
    for key, value in attrs.items():
        if value is None:
            continue
        if not isinstance(value, bool | int | float):
            value = redact.text(_dumps(value))
        clean[key] = value
    return name, clean


class _IdsFromSdk(RandomIdGenerator):
    """Makes the OTel trace ID equal to the SDK's (both are 128 bits), so the ID recorded in
    RunRecord.trace_id finds the same trace in traces.jsonl and in Jaeger."""

    def __init__(self) -> None:
        self.next_trace_id: int | None = None

    def generate_trace_id(self) -> int:
        trace_id, self.next_trace_id = self.next_trace_id, None
        return trace_id or super().generate_trace_id()


def otel_trace_id(sdk_trace_id: str) -> str:
    """The 32-hex OTel trace ID for an SDK trace ID ("trace_<32 hex>")."""
    return sdk_trace_id.removeprefix(SDK_PREFIX)


class OTelBridge(TracingProcessor):
    """An Agents SDK trace processor that emits OpenTelemetry spans.

    It collects a trace's spans until the trace ends, then emits them all at once: only then
    are all credential values of the run known, so the customer's first message (sent before
    any tool call) is redacted too. The cost: spans of a process killed mid-run are lost.
    """

    def __init__(self, provider: TracerProvider, ids: _IdsFromSdk):
        self._provider = provider
        self._ids = ids
        self._tracer = provider.get_tracer("bank_agent.tracing")
        self._pending: dict[str, dict] = {}  # SDK trace ID -> name, metadata, start, spans
        self._errors: dict[str, str] = {}  # SDK trace ID -> the run's error, if it failed

    def on_trace_start(self, trace) -> None:
        exported = trace.export() or {}
        self._pending[trace.trace_id] = {
            "name": trace.name,
            "metadata": exported.get("metadata") or {},
            "start": time.time_ns(),
            "spans": [],
        }

    def on_span_start(self, span) -> None:
        pass  # spans are emitted when the trace ends

    def on_span_end(self, span) -> None:
        pending = self._pending.get(span.trace_id)
        exported = span.export()
        if pending is not None and exported:
            pending["spans"].append(exported)

    def mark_error(self, sdk_trace_id: str, error: str) -> None:
        self._errors[sdk_trace_id] = error

    def on_trace_end(self, trace) -> None:
        pending = self._pending.pop(trace.trace_id, None)
        if pending is not None:
            self._emit(trace.trace_id, pending, self._errors.pop(trace.trace_id, None))

    def _emit(self, sdk_trace_id: str, pending: dict, error: str | None) -> None:
        spans = pending["spans"]
        redact = Redactor.for_spans(spans)
        end = time.time_ns()

        hex_id = otel_trace_id(sdk_trace_id)
        try:
            self._ids.next_trace_id = int(hex_id, 16)
        except ValueError:
            self._ids.next_trace_id = None  # a trace ID not made by the SDK: OTel picks one
        root = self._tracer.start_span(
            str(pending["name"]),
            context=Context(),  # always a new root: never a child of a span active elsewhere
            start_time=pending["start"],
            attributes={
                "agents.trace_id": sdk_trace_id,
                **{f"bank.{k}": redact.text(_dumps(v)) for k, v in pending["metadata"].items()},
            },
        )
        if error:
            root.set_status(Status(StatusCode.ERROR, redact.text(error)))

        # Parents before children: walk the tree from the root. A span whose parent is not in
        # this trace hangs under the root, so it is never dropped.
        ids = {s["id"] for s in spans}
        children: dict[str | None, list[dict]] = {}
        for s in spans:
            parent = s.get("parent_id") if s.get("parent_id") in ids else None
            children.setdefault(parent, []).append(s)

        def emit(parent_sdk_id: str | None, parent_otel) -> None:
            kids = sorted(children.get(parent_sdk_id, []), key=lambda s: s.get("started_at") or "")
            for s in kids:
                name, attrs = span_name_and_attributes(s["span_data"], redact)
                otel = self._tracer.start_span(
                    name,
                    context=otel_trace.set_span_in_context(parent_otel),
                    start_time=_ns(s.get("started_at"), pending["start"]),
                    attributes=attrs,
                )
                emit(s["id"], otel)
                if s.get("error"):
                    message = s["error"].get("message") or "error"
                    otel.set_status(Status(StatusCode.ERROR, redact.text(message)))
                otel.end(end_time=_ns(s.get("ended_at"), end))

        emit(None, root)
        root.end(end_time=end)

    def shutdown(self) -> None:
        self._provider.shutdown()

    def force_flush(self) -> None:
        self._provider.force_flush()


_bridge: OTelBridge | None = None
_trace_file: TextIO | None = None


def _otlp_endpoint() -> str | None:
    return (
        os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
        or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
        or None
    )


def enable(path: str | Path | None, exporters: list[SpanExporter] | None = None) -> OTelBridge:
    """Turn tracing on for this process: spans go to `path` (JSON lines) and, if
    OTEL_EXPORTER_OTLP_ENDPOINT is set, to that OTLP endpoint. `exporters`: tests only (an
    in-memory exporter). The SDK's own exporter to OpenAI is replaced, not added to."""
    global _bridge, _trace_file
    disable()
    ids = _IdsFromSdk()
    provider = TracerProvider(
        resource=Resource.create({"service.name": SERVICE_NAME}), id_generator=ids
    )
    if path is not None:
        _trace_file = open(path, "a", encoding="utf-8")  # noqa: SIM115 (closed in disable)
        exporter = ConsoleSpanExporter(
            out=_trace_file, formatter=lambda span: span.to_json(indent=None) + "\n"
        )
        provider.add_span_processor(SimpleSpanProcessor(exporter))  # written as each run ends
    for exporter in exporters or []:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    endpoint = _otlp_endpoint()
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        host = urlparse(endpoint).hostname or endpoint
        if host not in {"localhost", "127.0.0.1", "::1"}:
            print(
                f"WARNING: traces are also sent to {host}, which is not this machine: "
                "run data (synthetic) leaves it.",
                file=sys.stderr,
            )
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    _bridge = OTelBridge(provider, ids)
    set_trace_processors([_bridge])
    set_tracing_disabled(False)
    return _bridge


def disable() -> None:
    """Flush and stop tracing (a no-op when it is off). Call it before the process exits, so
    the OTLP batch is sent."""
    global _bridge, _trace_file
    if _bridge is not None:
        _bridge.force_flush()
        _bridge.shutdown()
        _bridge = None
    if _trace_file is not None:
        _trace_file.close()
        _trace_file = None
    set_trace_processors([])
    set_tracing_disabled(True)


def enabled() -> bool:
    return _bridge is not None


def ensure_no_upload() -> None:
    """Called by make_model: with tracing not enabled, the SDK's tracing stays off, so its
    default exporter never tries to upload to OpenAI."""
    if _bridge is None:
        set_tracing_disabled(True)


def new_trace_id() -> str:
    return gen_trace_id()


@contextmanager
def run_trace(name: str, trace_id: str, metadata: dict[str, str] | None = None) -> Iterator[None]:
    """One trace around one agent run (an approval pause and resume included). If the run
    raises, the trace's root span is marked as an error before it is emitted."""
    with sdk_trace(name, trace_id=trace_id, metadata=metadata):
        try:
            yield
        except BaseException as exc:
            if _bridge is not None:
                _bridge.mark_error(trace_id, f"{type(exc).__name__}: {exc}"[:500])
            raise
