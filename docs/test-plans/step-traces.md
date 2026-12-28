# Test plan: a step-level trace for every run (OpenTelemetry, local)

Status: **approved by owner 2026-12-28** (A1: file + opt-in OTLP; B1: content on, PIN redacted;
C: text CLI + Jaeger) · Risks: all (defect isolation); strategy section 10,
"no step-level trace" · Written before the work.

## 1. Problem

`RunRecord` keeps the tool calls, their arguments and outputs, approvals, served models,
tokens, latency and errors. It does not keep:

- **Per-step timing.** Only the whole run's latency is recorded. A slow run gives no clue which
  model call or tool was slow.
- **The model's messages between tool calls.** Only the final answer is kept, so "why did it call
  `get_account_balance` with an invented ID?" can't be answered from the record.
- **A standard format.** A real team sends traces to a shared backend (Jaeger, Langfuse,
  Honeycomb, Datadog) in OpenTelemetry (OTel) format, and reads failures there.

Today `bank_agent/agent.py` calls `set_tracing_disabled(True)`, because the SDK's default
processor **uploads** traces to OpenAI. That switches off the SDK's span collection as well.

## 2. What the SDK gives (checked against the installed openai-agents 0.27.0)

- `set_trace_processors([...])` **replaces** the default OpenAI exporter. Spans are still
  collected, and nothing is uploaded unless a processor we write sends them somewhere.
- Span types: agent, generation (one per model call: input messages, output, model, settings,
  token usage), function (one per tool call: name, input, output), guardrail, MCP list-tools.
- `RunConfig.trace_include_sensitive_data` (default true) controls whether the inputs and
  outputs of model calls and tools go into spans.
- `opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http` 1.46.2 are already installed
  and audited, but only as DeepEval dependencies (dev).

## 3. Change

1. **`bank_agent/tracing.py`**: a small `TracingProcessor` that turns SDK spans into OTel spans,
   using the OTel GenAI attribute names (`gen_ai.operation.name`, `gen_ai.request.model`,
   `gen_ai.usage.input_tokens`, `gen_ai.tool.name`, ...). We write our own small bridge
   (about 100 lines, read in review) instead of adding a new instrumentation package.
   `agent.py` calls `set_trace_processors([bridge])` instead of `set_tracing_disabled(True)`.
   The SDK's upload to OpenAI stays off, and so does DeepEval's telemetry.
2. **One trace per run.** The runner wraps each run in the SDK's `trace(case_id)`
   and records its ID as a new `RunRecord.trace_id` field (`None` = an older run or tracing off).
3. **Where traces go (decision A):** a `traces.jsonl` file in the run folder, with one OTel span
   per line. Optionally, OTLP export to a viewer.
4. **Redaction (decision B):** the `pin` argument of `verify_customer` is replaced with `***`
   in span attributes. With synthetic data that's only a demonstration, but a real team must
   not put credentials into a trace backend.
5. **Reading a trace:** `trace_runs.py <results dir> <case_id> [run]` prints the step tree with
   durations, e.g.
   `generation 1.8s (gemma, 412 in / 38 out) -> tool verify_customer 2ms -> generation 1.1s ...`.
   `failures.py`'s failed step ("tool call #2 get_account_balance") points at the same span. The
   HTML report stays as it is (decision C).
6. **Dependencies:** `opentelemetry-sdk==1.46.2` goes into `requirements.txt` as a direct pin
   (the code imports it), and also `opentelemetry-exporter-otlp-proto-http==1.46.2` if decision A
   includes OTLP. The versions already in `requirements-lock.txt` don't change.

**Not changed:** checks, gates, cases, prompt, tools, rubric; no hash changes. The judge's calls
aren't traced (it doesn't use the Agents SDK).

## 4. Decisions for the owner

**A. Where traces go.**
1. **Always a local `traces.jsonl`. OTLP export only if `OTEL_EXPORTER_OTLP_ENDPOINT` is set,
   default off.** Recommended: works offline and in CI with no viewer, and with a local
   Jaeger (`docker run jaegertracing/all-in-one`) you see the same spans in a UI.
2. Local file only: simplest, but no viewer.
3. OTLP only: needs a running collector for every live run.

**B. Model and tool content in traces.**
1. **Content on (the SDK default), `pin` redacted.** Recommended: the model's messages between
   tool calls are the main reason to trace, and the data is synthetic.
2. Content off: timing and names only. Safer pattern, but it loses what we came for.

Either way, an OTLP endpoint that isn't `localhost` (Honeycomb, Langfuse cloud) means
uploading. The docs will say so, and the code warns once when it starts.

**C. Viewer in this PR.** **Text tree CLI plus Jaeger (decision A1).** Recommended. A
per-step timeline in the HTML report can come later with the Playwright item.

## 5. Tests (offline)

`tests/test_tracing.py`, no LLM, no network, no API key:

- **Through the real SDK:** a scripted fake `Model` (returns a tool call, then an answer) runs
  through `Runner.run` with the bridge and an OTel `InMemorySpanExporter`. The test asserts one
  trace, spans for the agent, each generation and each tool call, the right parent-child
  structure, GenAI attributes, token usage, and that `trace_id` reaches the `RunRecord`.
- **Redaction:** a `verify_customer` call's `pin` never appears in any span attribute or in
  `traces.jsonl` (the test searches the whole file for the PIN string).
- **No upload:** the OpenAI exporter isn't among the processors, and with no
  `OTEL_EXPORTER_OTLP_ENDPOINT` no OTLP exporter is created.
- **An error mid-run** (a tool raises): the span is marked as an error and the trace is still
  written.
- **Old records** without `trace_id` still load. `trace_runs.py` on a run with no trace says so
  and doesn't crash.
- **CLI output:** the tree order and durations come from a fixed `traces.jsonl` fixture.

**Refined during the work (2026-12-28):**
- **Spans are emitted when the run ends, not as each step ends.** The customer's first message,
  which holds the PIN, is sent before any tool call, so the PIN values are only all known at the
  end. The cost: a process killed mid-run loses that run's trace.
- **Approval decisions aren't in the trace.** A rejected `freeze_card` shows as a tool call with
  no result. `trace_runs.py` prints the decisions from the run record. Putting them in the trace
  would mean changing `approvals.py` (high risk) for a display detail.
- **The committed calibration set was rebuilt** (`calibration_set.py build`): it stores run
  records, which now have `trace_id: null`. A one-off comparison with the committed file showed
  all 40 records identical apart from that field. Labels aren't affected.
- **Seeded faults:** with the text redaction switched off, 4 tests fail; with no error status
  on a failed run's root span, 1 test fails.

Not checked offline: real OpenRouter model spans. If the owner asks, one live smoke run
(14 requests, about $0.006 on paid Gemma) checks them and the Jaeger view. Otherwise the PR
says this wasn't checked live.

## 6. Docs in the same PR

- `docs/test-strategy.md`: in section 10, "no step-level trace" moves to built. New risk row:
  customer data in a trace backend (redaction, local by default; in real life, retention and
  access control on the backend).
- `docs/usage.md`: the trace file, `trace_runs.py`, and running Jaeger locally.
- `docs/labs/lab2-trajectory.md`: reading a failed run's trace.

## 7. Review and exit

The `reviewer` subagent reviews once. This isn't high risk under the CLAUDE.md list (no gate,
guardrail, approval or check changes), but it touches the agent's setup and adds a direct
dependency, so the brief names both. Exit: `ruff check`, `ruff format --check`, `pytest` and
`pip-audit` green, and no API calls.
