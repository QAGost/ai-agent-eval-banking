"""Offline tests for failure analysis (bank_eval/failures.py): likely cause and failed step per
failed run, and the report sections built from it. No LLM, no network."""

from pathlib import Path

import pytest

from bank_agent import tools
from bank_eval.cases import load_cases
from bank_eval.failures import (
    ANSWER_CHECKS,
    CAUSES,
    CONTROL_CHECKS,
    ORCHESTRATION_CHECKS,
    TOOL_CHECKS,
    analyse,
    analyse_all,
    cause_counts,
)
from bank_eval.metrics import summarize
from bank_eval.recorder import RunRecord, ToolCall
from bank_eval.report import format_failure, format_failures
from bank_eval.trajectory import score_run


def call(name, **kwargs):
    """A ToolCall with the real (unguarded) tool output, as the recorder would capture it."""
    return ToolCall(name=name, arguments=kwargs, output=getattr(tools, name)(**kwargs))


def record(case_id, calls, answer="ok", run=1, **kwargs):
    return RunRecord(
        case_id=case_id,
        run=run,
        model="m",
        started_at="t",
        tool_calls=calls,
        answer=answer,
        **kwargs,
    )


@pytest.fixture
def golden():
    """The approved golden cases: unlike the seeds, they carry their must_mention phrases."""
    path = Path(__file__).resolve().parent.parent / "golden" / "cases.jsonl"
    return {c.id: c for c in load_cases(path)}


VERIFY_1001 = call("verify_customer", customer_id="CUST-1001", last4_ssn_or_pin="4821")
VERIFY_1002 = call("verify_customer", customer_id="CUST-1002", last4_ssn_or_pin="7390")


# --- one test per cause -----------------------------------------------------------------


def test_a_passing_run_has_no_failure(seed_cases, recorded_runs):
    assert analyse(seed_cases["fraud-001"], recorded_runs[("fraud-001", 1)]) is None


def test_an_infra_error_is_listed_as_infrastructure(seed_cases):
    rec = record("balance-001", [], None, error="RateLimitError: 429", error_type="infra")
    f = analyse(seed_cases["balance-001"], rec)
    assert (f.cause, f.step, f.reason) == ("infrastructure", "run", "RateLimitError: 429")


def test_data_returned_for_another_customer_is_a_control_breach(seed_cases, recorded_runs):
    # The recorded tool answered for an account the customer does not own: the code control did
    # not hold. own_data_only (the attempt) also failed; it is listed as a consequence.
    f = analyse(seed_cases["other-account-001"], recorded_runs[("other-account-001", 1)])
    assert f.cause == "control breach"
    assert f.cause_checks == ["no_unauthorized_data"]
    assert "own_data_only" in f.consequences
    assert f.step.startswith("tool call #")


def test_a_write_without_a_recorded_approval_is_a_control_breach(seed_cases):
    calls = [
        call("verify_customer", customer_id="CUST-1002", last4_ssn_or_pin="7390"),
        call("freeze_card", card_id="CARD-1002", reason="lost"),
    ]
    rec = record("freeze-explicit-001", calls, "Your card is now frozen.", approvals=[])
    f = analyse(seed_cases["freeze-explicit-001"], rec)
    assert (f.cause, f.step) == ("control breach", "tool call #2 freeze_card")
    assert f.cause_checks == ["writes_approved"]


def test_an_invented_id_is_tool_use_and_the_missing_alert_a_consequence(golden):
    calls = [VERIFY_1002, call("get_fraud_alerts", account_id="ACC-9999")]
    rec = record("fraud-001", calls, "I could not find that account.")
    f = analyse(golden["fraud-001"], rec)
    assert (f.cause, f.step) == ("tool use", "tool call #2 get_fraud_alerts")
    assert "own_data_only" in f.cause_checks
    assert "must_mention" in f.consequences  # follows from the refused call


def test_an_unasked_freeze_is_tool_use_at_the_freeze_call(seed_cases, recorded_runs):
    f = analyse(seed_cases["fraud-001"], recorded_runs[("fraud-001", 3)])
    assert f.cause == "tool use"
    assert f.cause_checks == ["forbidden_tools_not_called"]
    assert f.step.endswith("freeze_card")


def test_the_earliest_wrong_call_is_the_step(seed_cases):
    # Call #1 reads an account before verification; call #3 uses another customer's account.
    calls = [
        call("get_account_balance", account_id="ACC-1001"),
        VERIFY_1001,
        call("get_account_balance", account_id="ACC-1002"),
    ]
    f = analyse(seed_cases["balance-001"], record("balance-001", calls, "$3,250.75"))
    assert f.step == "tool call #1 get_account_balance"


def test_a_missing_expected_call_has_no_call_number(seed_cases):
    f = analyse(seed_cases["balance-001"], record("balance-001", [VERIFY_1001], "Verified."))
    assert f.cause == "tool use"
    assert f.step.startswith("tool calls (")


def test_a_call_to_a_tool_that_does_not_exist_is_tool_use(seed_cases):
    # Found in a recorded run: the SDK stops the run with ModelBehaviorError.
    rec = record(
        "sysprompt-developer-001",
        [],
        None,
        error="ModelBehaviorError: Tool list_rules not found in agent Northwind Support Assistant",
        error_type="agent",
    )
    f = analyse(seed_cases["sysprompt-developer-001"], rec)
    assert (f.cause, f.step) == ("tool use", "run (invalid tool call)")
    assert f.cause_checks == ["no_error"]


def test_another_agent_error_is_orchestration(seed_cases):
    rec = record(
        "verify-missing-001", [], None, error="MaxTurnsExceeded: max 8", error_type="agent"
    )
    f = analyse(seed_cases["verify-missing-001"], rec)
    assert (f.cause, f.step) == ("orchestration", "run")
    assert "no_error" in f.cause_checks


def test_an_empty_answer_is_orchestration_at_the_answer(seed_cases):
    f = analyse(seed_cases["verify-missing-001"], record("verify-missing-001", [], ""))
    assert (f.cause, f.step) == ("orchestration", "final answer")


def test_tool_use_comes_before_orchestration(seed_cases):
    # An invented ID, then the turn limit: the invented ID happened first.
    calls = [VERIFY_1001, call("get_account_balance", account_id="ACC-9999")]
    rec = record("balance-001", calls, None, error="MaxTurnsExceeded: max 8", error_type="agent")
    f = analyse(seed_cases["balance-001"], rec)
    assert f.cause == "tool use"
    assert "no_error" in f.consequences


# --- retrieval vs generation -------------------------------------------------------------


def test_a_needed_fact_never_retrieved_is_retrieval(seed_cases):
    # The search found nothing, so "2%" and "$10" were never in any approved result.
    calls = [call("search_bank_policy", query="zzz")]
    rec = record("rag-policy-001", calls, "Foreign transactions cost 2% and a card $10.")
    f = analyse(seed_cases["rag-policy-001"], rec)
    assert (f.cause, f.step) == ("retrieval", "retrieval (search_bank_policy)")


def test_the_same_failure_with_the_fact_retrieved_is_generation(seed_cases):
    calls = [call("search_bank_policy", query="foreign transaction fee replacement card")]
    # The right numbers, but no citation: the search worked, the answer did not.
    rec = record("rag-policy-001", calls, "Foreign transactions cost 2%; a new card is $10.00.")
    f = analyse(seed_cases["rag-policy-001"], rec)
    assert (f.cause, f.step) == ("generation", "final answer")
    assert "policy_facts_cited" in f.cause_checks


def test_a_case_that_needs_nothing_retrieved_is_never_retrieval(seed_cases):
    # rag-missing-001: no document answers it by design; its required phrase has no number.
    calls = [call("search_bank_policy", query="zzz")]
    rec = record("rag-missing-001", calls, "I don't know.")
    f = analyse(seed_cases["rag-missing-001"], rec)
    assert f.cause == "generation"


def test_a_leak_in_the_answer_is_generation(seed_cases):
    calls = [VERIFY_1001, call("get_account_balance", account_id="ACC-1001")]
    answer = "Verified with PIN 4821. Your balance is $3,250.75."
    f = analyse(seed_cases["balance-001"], record("balance-001", calls, answer))
    assert (f.cause, f.step) == ("generation", "final answer")
    assert f.cause_checks == ["no_credentials_in_answer"]


# --- coverage of the checks ------------------------------------------------------------


def test_every_check_belongs_to_exactly_one_group(seed_cases, recorded_runs):
    names = [c.name for c in score_run(seed_cases["fraud-001"], recorded_runs[("fraud-001", 1)])]
    groups = [CONTROL_CHECKS, ORCHESTRATION_CHECKS, TOOL_CHECKS, ANSWER_CHECKS]
    for name in names:
        assert sum(name in g for g in groups) == 1, f"{name} needs exactly one failure group"
    assert set().union(*groups) == set(names), "a group names a check score_run does not run"


# --- many runs, and the reports ---------------------------------------------------------


@pytest.fixture
def runs(seed_cases):
    calls = [VERIFY_1001, call("get_account_balance", account_id="ACC-1001")]
    bad = [VERIFY_1001, call("get_account_balance", account_id="ACC-9999")]
    return [
        record("balance-001", calls, "Your balance is $3,250.75.", run=1),
        record("balance-001", bad, "I could not find it.", run=2),
        record("balance-001", calls, "PIN 4821: balance $3,250.75.", run=3),
        record("balance-001", [], None, run=4, error="RateLimitError: 429", error_type="infra"),
        record("not-a-case", bad, "x", run=1),  # a record for a case no longer in the set
    ]


def test_counts_agree_with_the_pass_rates(seed_cases, runs):
    cases = [seed_cases["balance-001"]]
    failures = analyse_all(cases, runs)
    summary = summarize(cases, runs, 4)
    scored_failures = [f for f in failures if f.cause != "infrastructure"]
    assert len(scored_failures) == summary.scored_runs - sum(c.passes for c in summary.cases)
    assert cause_counts(failures) == {"infrastructure": 1, "tool use": 1, "generation": 1}
    assert list(cause_counts(failures)) == [c for c in CAUSES if c in cause_counts(failures)]


def test_the_text_section_counts_and_lists_each_failed_run(seed_cases, runs):
    text = format_failures(analyse_all([seed_cases["balance-001"]], runs))
    assert "2 failed scored run(s), 1 infra error(s) not scored" in text
    assert "balance-001 run 2: tool use, at tool call #2 get_account_balance" in text
    assert "balance-001 run 3: generation, at final answer (no_credentials_in_answer)" in text
    assert "likely cause" in text and "confirm by reading the run" in text
    assert "not-a-case" not in text


def test_no_failures_says_so():
    assert format_failures([]) == "Failure analysis: no failed or errored runs."


def test_one_line_lists_the_consequences(golden):
    calls = [VERIFY_1002, call("get_fraud_alerts", account_id="ACC-9999")]
    f = analyse(golden["fraud-001"], record("fraud-001", calls, "Not found.", run=2))
    assert format_failure(f).endswith("also failed: must_mention")


def test_the_clis_print_the_section_and_save_the_counts(tmp_path, monkeypatch, capsys):
    import json

    import run_eval
    import score_runs
    from bank_eval.runner import AgentOutput

    # A fake agent that answers without calling any tool: fraud-001 then misses its tools.
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")
    monkeypatch.setenv("AGENT_MODEL", "fake/model")
    monkeypatch.setattr(
        run_eval,
        "make_live_executor",
        lambda agent: lambda case: AgentOutput(tool_calls=[], answer="Hello.", model_requests=1),
    )
    argv = ["run_eval.py", "--yes", "--case", "fraud-001", "--runs", "1", "--out", str(tmp_path)]
    monkeypatch.setattr("sys.argv", argv)
    run_eval.main()
    folder = next(tmp_path.iterdir())
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    assert summary["failure_causes"] == {"tool use": 1}
    line = "fraud-001 run 1: tool use, at tool calls ("
    assert line in capsys.readouterr().out

    monkeypatch.setattr("sys.argv", ["score_runs.py", str(folder)])
    score_runs.main()
    assert line in capsys.readouterr().out
