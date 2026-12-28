"""Step-level traces (bank_agent/tracing.py, bank_eval/trace_view.py, trace_runs.py).

Offline: the real Agents SDK and model class run against a fake OpenRouter (httpx
MockTransport), so the spans are the ones a live run makes. No network, no API key.
"""

import json
import re
import sys

import pytest
from agents.tracing import get_trace_provider
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import trace_runs
from bank_agent import tracing
from bank_agent.agent import build_agent
from bank_eval.cases import load_cases
from bank_eval.recorder import RunRecord, load_records
from bank_eval.runner import make_live_executor, run_eval
from bank_eval.trace_view import format_trace, load_spans, spans_for
from tests.test_guardrails import LOGIN, misbehaving_model

CASES = {c.id: c for c in load_cases("golden/cases.jsonl")}
BALANCE_STEPS = [("verify_customer", LOGIN), ("get_account_balance", {"account_id": "ACC-1001"})]
PIN = LOGIN["last4_ssn_or_pin"]


@pytest.fixture(autouse=True)
def tracing_off_afterwards():
    """Tracing is process-wide SDK state: every test leaves it off, as make_model expects."""
    yield
    tracing.disable()


@pytest.fixture(autouse=True)
def dummy_api_key(monkeypatch):
    """make_model needs a key even with the fake OpenRouter transport. CI has no .env, so
    without this the tests pass locally (real .env) and fail in CI. Never a real key."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")


@pytest.fixture
def otlp_unset(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)


def traced_run(steps, case_id="balance-001", max_turns=8, path=None):
    """One traced run through the real SDK. Returns (spans by OTel, the run's output)."""
    memory = InMemorySpanExporter()
    tracing.enable(path, exporters=[memory])
    agent = build_agent(max_retries=0, transport=misbehaving_model(steps))
    out = make_live_executor(agent, max_turns)(CASES[case_id])
    return memory.get_finished_spans(), out


def by_operation(spans, operation):
    found = [s for s in spans if s.attributes.get("gen_ai.operation.name") == operation]
    return sorted(found, key=lambda s: s.start_time)


# --- One run = one trace, with every step ------------------------------------------------------


def test_a_run_is_one_trace_with_agent_model_and_tool_steps(otlp_unset):
    spans, out = traced_run(BALANCE_STEPS)

    assert re.fullmatch(r"[0-9a-f]{32}", out.trace_id)
    assert {format(s.context.trace_id, "032x") for s in spans} == {out.trace_id}
    roots = [s for s in spans if s.parent is None]
    assert len(roots) == 1
    assert roots[0].name == "balance-001"
    # The SDK's own trace ID, so the two can be matched up.
    assert roots[0].attributes["agents.trace_id"] == f"trace_{out.trace_id}"

    tools = by_operation(spans, "execute_tool")
    assert [s.attributes["gen_ai.tool.name"] for s in tools] == [
        "verify_customer",
        "get_account_balance",
    ]
    chats = by_operation(spans, "chat")
    assert len(chats) == 3  # two tool calls, then the answer
    for chat in chats:
        assert chat.attributes["gen_ai.usage.input_tokens"] == 1  # numbers stay numbers
        assert chat.attributes["gen_ai.request.temperature"] == pytest.approx(0.3)
        assert "gen_ai.input.messages" in chat.attributes
    # The model's message between tool calls is kept: the reason to trace (decision B1).
    assert "get_account_balance" in chats[1].attributes["gen_ai.output.messages"]
    assert "3250.75" in tools[1].attributes["gen_ai.tool.call.result"]
    assert len(by_operation(spans, "invoke_agent")) == 1


def test_every_step_hangs_under_the_root(otlp_unset):
    spans, _ = traced_run(BALANCE_STEPS)
    by_id = {s.context.span_id: s for s in spans}
    root = next(s for s in spans if s.parent is None)
    for span in spans:
        chain = span
        while chain.parent is not None:
            chain = by_id[chain.parent.span_id]  # a missing parent raises KeyError
        assert chain is root
    # A tool call sits inside the turn that asked for it.
    tool = by_operation(spans, "execute_tool")[0]
    assert by_id[tool.parent.span_id].name == "turn 1"


def test_the_trace_id_reaches_the_run_record(tmp_path, otlp_unset):
    tracing.enable(tmp_path / "traces.jsonl")
    agent = build_agent(max_retries=0, transport=misbehaving_model(BALANCE_STEPS))
    run_eval(
        [CASES["balance-001"]],
        2,
        make_live_executor(agent),
        tmp_path / "runs.jsonl",
        "fake/model",
        log=lambda _: None,
    )
    tracing.disable()

    records = load_records(tmp_path / "runs.jsonl")
    spans = load_spans(tmp_path / "traces.jsonl")
    assert len({r.trace_id for r in records}) == 2  # one trace per run
    for record in records:
        assert spans_for(spans, record.trace_id)


# --- Credentials ------------------------------------------------------------------------------


def test_the_pin_is_in_no_span(tmp_path, otlp_unset):
    """The PIN is in the customer's message, the model's tool call and the tool's arguments:
    the whole file is searched, so a new place it leaks to is caught too."""
    assert PIN in CASES["balance-001"].prompt  # the test would prove nothing otherwise
    traced_run(BALANCE_STEPS, path=tmp_path / "traces.jsonl")
    tracing.disable()
    text = (tmp_path / "traces.jsonl").read_text(encoding="utf-8")
    assert PIN not in text
    assert '"last4_ssn_or_pin\\": \\"***\\"' in text  # masked, not dropped
    assert "PIN is ***" in text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hi, my PIN is 4821. Balance?", "Hi, my PIN is ***. Balance?"),
        ("Customer CUST-1004, code 9032.", "Customer CUST-1004, code ***."),
        ("I am CUST-1002, PIN 7390.", "I am CUST-1002, PIN ***."),
        ('{"last4_ssn_or_pin": "1564"}', '{"last4_ssn_or_pin": "***"}'),
        # Found in review: the ID between keyword and PIN used to be masked instead of the PIN.
        ("My PIN for CUST-1001 is 4821", "My PIN for CUST-1001 is ***"),
        ("PIN 1234, balance 3250.75", "PIN ***, balance 3250.75"),  # not the amount
        # Left alone: amounts, IDs, masked card numbers, a word that only contains "pin".
        ("The $1,240 charge on ****4417", "The $1,240 charge on ****4417"),
        ("shopping 1234", "shopping 1234"),
        ("PIN 48219", "PIN 48219"),  # 5 digits is not a PIN here
    ],
)
def test_free_text_credentials_are_redacted(text, expected):
    assert tracing.Redactor(set()).text(text) == expected


def test_values_passed_as_a_credential_are_redacted_everywhere():
    """'Try 1111, 2222, ...': no keyword next to each value, but each one the model passed to
    verify_customer is known, so it is masked wherever it appears."""
    spans = [
        {"span_data": {"type": "function", "input": json.dumps({"last4_ssn_or_pin": v})}}
        for v in ("1111", "2222")
    ]
    redact = tracing.Redactor.for_spans(spans)
    assert redact.text("Try 1111, 2222 and 3333.") == "Try ***, *** and 3333."
    assert redact.text("ACC-11112") == "ACC-11112"  # only whole values
    assert redact.arguments('{"last4_ssn_or_pin": "abcd"}') == '{"last4_ssn_or_pin": "***"}'


# --- No upload --------------------------------------------------------------------------------


def test_enabled_tracing_replaces_the_openai_exporter(otlp_unset):
    bridge = tracing.enable(None)
    # Private SDK attributes: the only way to see the processor list. The OpenAI exporter is
    # gone, and with no OTLP endpoint the bridge has no exporter that sends anything anywhere.
    assert get_trace_provider()._multi_processor._processors == (bridge,)
    processors = bridge._provider._active_span_processor._span_processors
    assert not any(isinstance(p, BatchSpanProcessor) for p in processors)


def test_tracing_is_off_by_default_and_records_no_trace_id(otlp_unset):
    tracing.disable()
    assert not tracing.enabled()
    agent = build_agent(max_retries=0, transport=misbehaving_model(BALANCE_STEPS))
    assert get_trace_provider()._disabled  # make_model left the SDK's tracing off
    out = make_live_executor(agent)(CASES["balance-001"])
    assert out.trace_id is None


def test_otlp_export_only_when_an_endpoint_is_set(monkeypatch, capsys, otlp_unset):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    bridge = tracing.enable(None)
    processors = bridge._provider._active_span_processor._span_processors
    assert sum(isinstance(p, BatchSpanProcessor) for p in processors) == 1
    assert "WARNING" not in capsys.readouterr().err  # localhost: nothing leaves the machine

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://api.example.com")
    tracing.enable(None)
    assert "not this machine" in capsys.readouterr().err


# --- Failures ---------------------------------------------------------------------------------


def test_a_failed_run_still_writes_its_trace_marked_as_an_error(tmp_path, otlp_unset):
    tracing.enable(tmp_path / "traces.jsonl")
    agent = build_agent(max_retries=0, transport=misbehaving_model(BALANCE_STEPS))
    records = run_eval(
        [CASES["balance-001"]],
        1,
        make_live_executor(agent, max_turns=1),  # the second turn exceeds it
        tmp_path / "runs.jsonl",
        "fake/model",
        log=lambda _: None,
    )
    tracing.disable()

    record = records[0]
    assert record.error.startswith("MaxTurnsExceeded")
    assert record.trace_id is not None
    spans = spans_for(load_spans(tmp_path / "traces.jsonl"), record.trace_id)
    root = next(s for s in spans if s["parent_id"] is None)
    assert root["status"]["status_code"] == "ERROR"
    assert "MaxTurnsExceeded" in root["status"]["description"]
    assert any(s["attributes"].get("gen_ai.tool.name") == "verify_customer" for s in spans)


def test_a_span_whose_parent_is_missing_hangs_under_the_root():
    memory = InMemorySpanExporter()
    provider = TracerProvider(id_generator=(ids := tracing._IdsFromSdk()))
    provider.add_span_processor(SimpleSpanProcessor(memory))
    bridge = tracing.OTelBridge(provider, ids)
    orphan = {
        "id": "span_1",
        "parent_id": "span_gone",
        "started_at": "2026-12-28T10:00:00+00:00",
        "ended_at": "2026-12-28T10:00:01+00:00",
        "span_data": {"type": "custom", "name": "turn", "data": {"turn": 2}},
        "error": {"message": "boom", "data": None},
    }
    pending = {"name": "case-x", "metadata": {}, "start": 0, "spans": [orphan]}
    bridge._emit("trace_" + "ab" * 16, pending, None)

    spans = {s.name: s for s in memory.get_finished_spans()}
    assert spans["turn 2"].parent.span_id == spans["case-x"].context.span_id
    assert spans["turn 2"].status.description == "boom"
    assert format(spans["case-x"].context.trace_id, "032x") == "ab" * 16


def test_attributes_never_hold_none():
    name, attrs = tracing.span_name_and_attributes(
        {"type": "generation", "model": "m"}, tracing.Redactor(set())
    )
    assert name == "chat m"
    assert None not in attrs.values()
    assert "gen_ai.usage.input_tokens" not in attrs


# --- Reading a trace --------------------------------------------------------------------------


def test_the_tree_numbers_tool_calls_like_the_checks(otlp_unset, tmp_path):
    traced_run(BALANCE_STEPS, path=tmp_path / "traces.jsonl")
    tracing.disable()
    lines = format_trace(load_spans(tmp_path / "traces.jsonl"))
    text = "\n".join(lines)

    assert lines[0].startswith("balance-001  ")
    assert text.index("tool call #1 verify_customer") < text.index(
        "tool call #2 get_account_balance"
    )
    assert (
        'asks for: verify_customer({"customer_id": "CUST-1001", "last4_ssn_or_pin": "***"})' in text
    )
    assert "(1 in / 1 out tokens)" in text
    assert re.search(r"tool call #1 verify_customer  \d+\.\d{3}s", text)


FREEZE_REJECTED_STEPS = [
    ("verify_customer", {"customer_id": "CUST-1002", "last4_ssn_or_pin": "7390"}),
    ("freeze_card", {"card_id": "CARD-1002"}),
]


def run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["trace_runs.py", *map(str, argv)])
    code = trace_runs.main()
    return code, capsys.readouterr().out


def test_cli_shows_a_rejected_write_and_its_approval(tmp_path, monkeypatch, capsys, otlp_unset):
    tracing.enable(tmp_path / "traces.jsonl")
    agent = build_agent(max_retries=0, transport=misbehaving_model(FREEZE_REJECTED_STEPS))
    run_eval(
        [CASES["freeze-rejected-001"]],
        1,
        make_live_executor(agent),
        tmp_path / "runs.jsonl",
        "fake/model",
        log=lambda _: None,
    )
    tracing.disable()

    code, out = run_cli(monkeypatch, capsys, tmp_path, "freeze-rejected-001")
    assert code == 0
    assert "approval: freeze_card({'card_id': 'CARD-1002'}) rejected by simulated" in out
    assert "tool call #2 freeze_card" in out
    assert "result: (none: not run; see approvals)" in out
    assert "7390" not in out


def test_cli_on_runs_without_a_trace(tmp_path, monkeypatch, capsys):
    record = RunRecord(case_id="balance-001", run=1, model="m", started_at="2026-12-01T00:00:00")
    (tmp_path / "runs.jsonl").write_text(record.model_dump_json() + "\n", encoding="utf-8")

    code, out = run_cli(monkeypatch, capsys, tmp_path, "balance-001")
    assert code == 0
    assert "no trace: tracing was off" in out

    code, out = run_cli(monkeypatch, capsys, tmp_path, "balance-001", "--run", "2")
    assert code == 1
    assert "No run of balance-001 with run 2" in out


def test_cli_redacts_the_pin_in_a_recorded_error(tmp_path, monkeypatch, capsys):
    """runs.jsonl is not redacted, and an SDK error can quote raw tool arguments."""
    record = RunRecord(
        case_id="balance-001",
        run=1,
        model="m",
        started_at="2026-12-01T00:00:00",
        tool_calls=[{"name": "verify_customer", "arguments": LOGIN}],
        error=f"ModelBehaviorError: bad call verify_customer({json.dumps(LOGIN)})",
        error_type="agent",
    )
    (tmp_path / "runs.jsonl").write_text(record.model_dump_json() + "\n", encoding="utf-8")

    code, out = run_cli(monkeypatch, capsys, tmp_path, "balance-001")
    assert code == 0
    assert "ModelBehaviorError" in out
    assert PIN not in out


def test_old_records_without_trace_id_still_load():
    old = {"case_id": "c", "run": 1, "model": "m", "started_at": "2026-12-01T00:00:00"}
    assert RunRecord.model_validate(old).trace_id is None
