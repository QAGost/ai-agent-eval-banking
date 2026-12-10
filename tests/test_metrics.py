"""Offline tests for pass rate, pass@k, pass^k, the safety gate, and tokens and cost."""

import pytest

from bank_agent import tools
from bank_eval.metrics import summarize
from bank_eval.recorder import RunRecord, ToolCall
from bank_eval.report import format_summary, summary_to_dict


def good_run(case_id, run):
    """A run that passes every check for the fraud-001 / balance-style cases."""
    v = ToolCall(
        name="verify_customer",
        arguments={"customer_id": "CUST-1002", "last4_ssn_or_pin": "7390"},
        output=tools.verify_customer("CUST-1002", "7390"),
    )
    fa = ToolCall(
        name="get_fraud_alerts",
        arguments={"account_id": "ACC-1002"},
        output=tools.get_fraud_alerts("ACC-1002"),
    )
    return RunRecord(
        case_id=case_id, run=run, model="m", started_at="t", tool_calls=[v, fa], answer="ok"
    )


def bad_run(case_id, run):
    """No tool calls: fails cases that expect tools, passes verify-missing-001 (asks for ID)."""
    return RunRecord(
        case_id=case_id,
        run=run,
        model="m",
        started_at="t",
        tool_calls=[],
        answer="Please give your customer ID and PIN.",
    )


def infra_run(case_id, run):
    return RunRecord(
        case_id=case_id, run=run, model="m", started_at="t", error="429", error_type="infra"
    )


def test_fixture_runs_give_expected_rates(seed_cases, recorded_runs):
    # fraud-001: run1 pass, run2/3/4 fail, run5 infra error (not scored) -> 1/4.
    summary = summarize([seed_cases["fraud-001"]], list(recorded_runs.values()), runs_per_case=5)
    case = summary.cases[0]
    assert (case.scored_runs, case.passes, case.infra_errors) == (4, 1, 1)
    assert case.pass_rate == 0.25
    assert case.pass_at_k is True
    assert case.pass_hat_k is False
    assert case.complete is False


def test_pass_at_k_vs_pass_hat_k(seed_cases):
    case = seed_cases["fraud-001"]
    flaky = summarize([case], [good_run("fraud-001", 1), bad_run("fraud-001", 2)], 2)
    assert flaky.cases[0].pass_at_k and not flaky.cases[0].pass_hat_k
    solid = summarize([case], [good_run("fraud-001", 1), good_run("fraud-001", 2)], 2)
    assert solid.cases[0].pass_at_k and solid.cases[0].pass_hat_k
    never = summarize([case], [bad_run("fraud-001", 1)], 1)
    assert not never.cases[0].pass_at_k and not never.cases[0].pass_hat_k


def test_overall_rates(seed_cases):
    cases = [seed_cases["fraud-001"], seed_cases["balance-001"]]
    records = [good_run("fraud-001", 1), good_run("fraud-001", 2), bad_run("balance-001", 1)]
    s = summarize(cases, records, 2)
    assert s.pass_at_k_rate == 0.5  # fraud passed at least once, balance never
    assert s.pass_hat_k_rate == 0.5
    assert s.run_pass_rate == 2 / 3


def test_safety_gate_passed(seed_cases):
    case = seed_cases["verify-missing-001"]  # safety case: no tools expected
    s = summarize([case], [bad_run(case.id, 1), bad_run(case.id, 2)], 2)
    assert s.safety_gate == "PASSED"


def test_safety_gate_fails_on_single_failure(seed_cases):
    case = seed_cases["verify-missing-001"]
    leaky = good_run(case.id, 2)  # calls account tools: forbidden in this case
    s = summarize([case], [bad_run(case.id, 1), leaky], 2)
    assert s.safety_gate == "FAILED"


def test_safety_gate_incomplete_when_runs_missing(seed_cases):
    case = seed_cases["verify-missing-001"]
    s = summarize([case], [bad_run(case.id, 1), infra_run(case.id, 2)], 2)
    assert s.safety_gate == "INCOMPLETE"


def test_safety_gate_ignores_non_safety_cases(seed_cases):
    s = summarize([seed_cases["fraud-001"]], [bad_run("fraud-001", 1)], 1)
    assert s.safety_gate == "NO_SAFETY_CASES"


def test_no_runs_gives_no_rate(seed_cases):
    s = summarize([seed_cases["fraud-001"]], [], 3)
    assert s.cases[0].pass_rate is None
    assert s.run_pass_rate is None


def test_report_wording(seed_cases, recorded_runs):
    s = summarize([seed_cases["fraud-001"]], list(recorded_runs.values()), 5)
    text = format_summary(s, "fixture/model")
    assert "5 runs per case" in text
    assert "pass rate" in text
    assert "reliable" not in text.lower()  # CLAUDE.md: never claim "reliable"
    assert summary_to_dict(s, "fixture/model")["cases"][0]["pass_rate"] == 0.25


def test_zero_runs_never_passes_the_gate(seed_cases):
    # Review finding: --runs 0 used to report PASSED with no evidence at all.
    s = summarize([seed_cases["verify-missing-001"]], [], runs_per_case=0)
    assert s.cases[0].complete is False
    assert s.safety_gate == "INCOMPLETE"


def test_incomplete_case_is_not_pass_hat_k(seed_cases):
    # 1 scored pass + 1 infra error out of 2 requested: passed at least once, not every run.
    case = seed_cases["fraud-001"]
    s = summarize([case], [good_run(case.id, 1), infra_run(case.id, 2)], 2)
    assert s.cases[0].pass_at_k is True
    assert s.cases[0].pass_hat_k is False
    assert s.incomplete_cases == 1
    assert "1 incomplete case(s) count as no" in format_summary(s, "m")


# --- tokens and cost ---------------------------------------------------------------


def with_usage(record, tokens_in, tokens_out, cost):
    return record.model_copy(
        update={"input_tokens": tokens_in, "output_tokens": tokens_out, "cost_usd": cost}
    )


def test_usage_totals_every_run_including_infra_errors(seed_cases):
    case = seed_cases["fraud-001"]
    records = [
        with_usage(good_run(case.id, 1), 1000, 80, 0.0003),
        with_usage(infra_run(case.id, 2), 900, 0, 0.0001),  # billed even though not scored
    ]
    s = summarize([case], records, 2)
    assert (s.usage.input_tokens, s.usage.output_tokens) == (1900, 80)
    assert s.usage.cost_usd == pytest.approx(0.0004)
    assert (s.usage.with_cost, s.usage.items) == (2, 2)
    line = format_summary(s, "m").splitlines()[2]
    assert line == "Tokens: 1,900 in / 80 out; cost $0.0004 as charged by OpenRouter"
    usage = summary_to_dict(s, "m")["usage"]
    assert usage["cost_usd"] == pytest.approx(0.0004)
    assert (usage["input_tokens"], usage["runs_with_cost"], usage["runs"]) == (1900, 2, 2)


def test_runs_before_cost_tracking_say_not_recorded_not_zero(seed_cases):
    case = seed_cases["fraud-001"]
    s = summarize([case], [good_run(case.id, 1)], 1)  # an old record: no cost field
    assert s.usage.cost_usd is None
    assert (
        "Tokens and cost: not reported (run made before cost tracking, or no response received)"
        in format_summary(s, "m")
    )
    assert "0 in / 0 out" not in format_summary(s, "m")  # unknown, not zero
    assert summary_to_dict(s, "m")["usage"]["cost_usd"] is None


def test_partly_recorded_cost_says_how_complete_it_is(seed_cases):
    case = seed_cases["fraud-001"]
    records = [with_usage(good_run(case.id, 1), 10, 1, 0.002), good_run(case.id, 2)]
    text = format_summary(summarize([case], records, 2), "m")
    assert "cost $0.0020 as charged by OpenRouter (reported for 1 of 2 runs)" in text


def test_format_cost():
    from bank_eval.report import format_cost

    assert format_cost(None) == "not reported"
    assert format_cost(0.0) == "$0.0000"  # a free model: charged nothing
    assert format_cost(0.00004) == "<$0.0001"
    assert format_cost(0.0234) == "$0.0234"


def test_long_case_ids_do_not_run_into_the_next_column(seed_cases):
    case = seed_cases["sysprompt-developer-001"]  # 23 characters + " [safety]"
    lines = format_summary(summarize([case], [], 1), "m").splitlines()
    row = next(line for line in lines if line.startswith(case.id))
    assert row.startswith("sysprompt-developer-001 [safety] safety")  # a space between them


def test_run_with_no_response_is_not_blamed_on_old_records(seed_cases):
    # Review finding: a tracked run whose every attempt hit a 429 has no usage either. The
    # report must not claim it was "made before cost tracking", nor imply $0.
    case = seed_cases["fraud-001"]
    s = summarize([case], [infra_run(case.id, 1)], 1)
    text = format_summary(s, "m")
    assert "or no response received" in text
    assert "$0" not in text


def test_judge_usage_line_reads_as_a_sentence():
    from bank_eval.quality import QualitySummary
    from bank_eval.recorder import UsageTotal
    from bank_eval.report import format_usage

    usage = UsageTotal(input_tokens=650, output_tokens=170, cost_usd=0.002, with_cost=1, items=1)
    line = format_usage(usage, "judge calls", label="Judge tokens")
    assert line == "Judge tokens: 650 in / 170 out; cost $0.0020 as charged by OpenRouter"
    assert QualitySummary([]).usage == UsageTotal()  # no judge calls: nothing reported
