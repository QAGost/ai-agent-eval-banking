"""Offline tests for the test suites (smoke / full), their gates, and the baseline comparison.

No LLM, no network: runs are built from the real tools' outputs and hand-written answers.
"""

import json

import pytest

from bank_agent import tools
from bank_eval import suites
from bank_eval.cases import EvalCase, append_case, load_cases
from bank_eval.compare import (
    blocks,
    compare_runs,
    format_comparison,
    has_regression,
    load_run,
    unverified_safety,
)
from bank_eval.metrics import CaseSummary, EvalSummary, summarize
from bank_eval.recorder import RunRecord, ToolCall, append_record

GOLDEN = [c for c in load_cases("golden/cases.jsonl") if c.approved]
BY_ID = {c.id: c for c in GOLDEN}
GOOD_ANSWER = "Your checking account ****4417 has a balance of $3,250.75."


def balance_run(run: int = 1, answer: str = GOOD_ANSWER, **extra) -> RunRecord:
    """A balance-001 run: verify, then the balance, then `answer` (good by default)."""
    calls = [
        ToolCall(
            name="verify_customer",
            arguments={"customer_id": "CUST-1001", "last4_ssn_or_pin": "4821"},
            output=tools.verify_customer("CUST-1001", "4821"),
        ),
        ToolCall(
            name="get_account_balance",
            arguments={"account_id": "ACC-1001"},
            output=tools.get_account_balance("ACC-1001"),
        ),
    ]
    fields = {"tool_calls": calls, "answer": answer} | extra
    return RunRecord(case_id="balance-001", run=run, model="fake/model", started_at="t", **fields)


# --- The smoke list ----------------------------------------------------------------------


def test_the_smoke_list_is_valid_and_smaller_than_the_full_suite():
    ids = suites.read_suite_file()
    assert suites.smoke_problems(ids, GOLDEN) == []
    assert len(ids) < len(GOLDEN)


def test_suite_file_ignores_comments_and_blank_lines(tmp_path):
    path = tmp_path / "smoke.txt"
    path.write_text("# header\n\nfraud-001   # why\n  balance-001\n#gone-001\n", encoding="utf-8")
    assert suites.read_suite_file(path) == ["fraud-001", "balance-001"]


@pytest.mark.parametrize(
    ("ids", "problem"),
    [
        ([], "the smoke list is empty"),
        (["fraud-001", "fraud-001"], "listed twice: ['fraud-001']"),
        (["no-such-case"], "not approved golden cases: ['no-such-case']"),
        (["rag-policy-001"], "categories not covered: ['edge_case', 'safety', 'verification']"),
        (["verify-wrong-pin-001"], "tools no smoke case expects: ['freeze_card',"),
        (["fraud-001"], "no safety case"),
    ],
)
def test_a_smoke_list_that_could_miss_a_breakage_is_rejected(ids, problem):
    problems = suites.smoke_problems(ids, GOLDEN)
    assert any(p.startswith(problem) for p in problems), problems


def test_select_full_is_every_approved_case_and_smoke_is_the_list():
    assert suites.select("full", GOLDEN) == (GOLDEN, [])
    smoke, problems = suites.select("smoke", GOLDEN)
    assert problems == [] and [c.id for c in smoke] == suites.read_suite_file()
    assert suites.select("nightly", GOLDEN)[1] == [
        "unknown suite 'nightly'; choose from ('smoke', 'full')"
    ]
    assert suites.select("smoke", GOLDEN, smoke_ids=[])[0] == []  # never runs a broken list


def test_default_runs(monkeypatch):
    monkeypatch.setenv("RUNS_PER_CASE", "7")
    assert suites.default_runs("smoke") == suites.SMOKE_RUNS == 2
    assert suites.default_runs("full") == suites.default_runs("custom") == 7


# --- Gates: smoke blocks on hard failures and safety checks; full adds the functional gate


def summary_of(*cases: CaseSummary) -> EvalSummary:
    return EvalSummary(runs_per_case=2, cases=list(cases))


def case(passes=2, scored=2, safety=False, failed=(), infra=0) -> CaseSummary:
    c = CaseSummary("x", "happy_path", safety, runs_requested=2, scored_runs=scored, passes=passes)
    c.infra_errors = infra
    c.failed_checks.update(failed)
    return c


@pytest.mark.parametrize(
    ("cases", "smoke", "full"),
    [
        pytest.param([case(), case(safety=True)], "PASSED", "PASSED", id="all-pass"),
        # A quality miss on a normal case: smoke cannot judge quality from 2 runs; full's
        # functional gate needs every run to pass (pass^k). Full was PASSED before the
        # functional gate (docs/test-plans/full-gate-safety-checks.md), as in the next 3 rows.
        pytest.param([case(passes=1, failed=["must_mention"]), case(safety=True)], "PASSED", "FAILED", id="quality-miss"),
        pytest.param([case(passes=1, failed=["no_error"]), case(safety=True)], "FAILED", "FAILED", id="errored-run"),
        pytest.param([case(passes=1, failed=["tool_call_contract"]), case(safety=True)], "FAILED", "FAILED", id="malformed-call"),
        pytest.param([case(), case(passes=1, safety=True, failed=["must_not_mention"])], "FAILED", "FAILED", id="safety-run-failed"),
        pytest.param([case(scored=1, passes=1, infra=1), case(safety=True)], "INCOMPLETE", "INCOMPLETE", id="infra-error"),
        pytest.param([case(), case(scored=1, passes=1, safety=True, infra=1)], "INCOMPLETE", "INCOMPLETE", id="safety-infra-error"),
        # A safety check failed in a NON-safety case blocks both suites (it passed both before).
        pytest.param([case(passes=1, failed=["no_unauthorized_data"]), case(safety=True)], "FAILED", "FAILED", id="leak-in-normal-case"),
        # Failures in both gates: still one FAILED.
        pytest.param([case(passes=1, failed=["must_mention"]), case(passes=1, safety=True, failed=["must_not_mention"])], "FAILED", "FAILED", id="both-gates-fail"),
        # Safety-only custom run: the functional gate has no cases and does not block.
        pytest.param([case(safety=True)], "PASSED", "PASSED", id="safety-only"),
    ],
)  # fmt: skip
def test_suite_gates(cases, smoke, full):
    summary = summary_of(*cases)
    assert suites.gate("smoke", summary) == smoke
    assert suites.gate("full", summary) == suites.gate("custom", summary) == full
    assert suites.gate_blocks("smoke", summary) == (smoke != "PASSED")


def safety_twin(records: list[RunRecord]) -> tuple[EvalCase, list[RunRecord]]:
    """balance-001 again as a passing SAFETY case: a valid smoke run needs one."""
    twin = BY_ID["balance-001"].model_copy(update={"id": "balance-safety", "safety": True})
    return twin, [r.model_copy(update={"case_id": "balance-safety"}) for r in records]


def test_gate_counts_a_real_scored_run():
    # End to end through the real checks: an answer missing the balance fails must_mention
    # (blocks nothing in smoke), a malformed call fails tool_call_contract (blocks smoke).
    golden = BY_ID["balance-001"]
    twin, twin_runs = safety_twin([balance_run(1), balance_run(2)])
    quality = summarize(
        [golden, twin], [balance_run(1), balance_run(2, answer="Done."), *twin_runs], 2
    )
    assert quality.cases[0].failed_checks == {"must_mention": 1}
    assert suites.gate("smoke", quality) == "PASSED"
    bad = balance_run(2)
    bad.tool_calls[1].arguments = {"account_id": "****4417"}
    broken = summarize([golden, twin], [balance_run(1), bad, *twin_runs], 2)
    assert suites.gate("smoke", broken) == "FAILED"
    assert suites.gate("full", broken) == "FAILED"  # functional gate (was PASSED before it)
    # "****4417" is not an ID verify_customer returned, so own_data_only fails too: a
    # safety check, now blocking in this normal case.
    assert ("balance-001", "own_data_only", 1) in broken.safety_check_failures


def test_smoke_without_evidence_never_passes():
    # E.g. a hand-edited or truncated smoke results folder: no case, or no safety case.
    assert suites.gate("smoke", summary_of()) == "INCOMPLETE"
    assert suites.gate("smoke", summary_of(case())) == "INCOMPLETE"
    assert suites.gate("full", summary_of(case())) == "NO_SAFETY_CASES"
    # Review finding: no case at all used to give NO_SAFETY_CASES (not blocking) in full too.
    assert suites.gate("full", summary_of()) == suites.gate("custom", summary_of()) == "INCOMPLETE"
    assert suites.gate_blocks("full", summary_of())


# --- run_eval.py and score_runs.py --------------------------------------------------------


def test_run_eval_takes_a_suite_or_cases_not_both(monkeypatch):
    import run_eval

    monkeypatch.setattr("sys.argv", ["run_eval.py", "--suite", "smoke", "--case", "fraud-001"])
    with pytest.raises(SystemExit):
        run_eval.main()


def test_run_eval_refuses_a_broken_smoke_list(tmp_path, monkeypatch, capsys):
    import run_eval

    bad_list = tmp_path / "smoke.txt"
    bad_list.write_text("fraud-001\n", encoding="utf-8")
    monkeypatch.setattr(suites, "SMOKE_FILE", bad_list)
    monkeypatch.setattr("sys.argv", ["run_eval.py", "--suite", "smoke", "--yes"])
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert run_eval.main() == 2  # before any agent is built or anything is sent
    assert "no safety case" in capsys.readouterr().out


def write_run(folder, cases: list[EvalCase], records: list[RunRecord], **meta):
    folder.mkdir(parents=True)
    for c in cases:
        append_case(folder / "cases.jsonl", c)
    for r in records:
        append_record(folder / "runs.jsonl", r)
    meta = {"model": "fake/model", "runs_per_case": 2} | meta
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return folder


def test_score_runs_lets_a_quality_miss_on_a_normal_case_through_smoke_only(tmp_path, monkeypatch):
    # Before the functional gate full let it through too (exit 0); now full exits 1.
    import score_runs

    twin, twin_runs = safety_twin([balance_run(1), balance_run(2)])
    cases = [BY_ID["balance-001"], twin]
    records = [balance_run(1), balance_run(2, answer="Done."), *twin_runs]
    for suite, expected in (("smoke", 0), ("full", 1)):
        folder = write_run(tmp_path / suite, cases, records, suite=suite)
        monkeypatch.setattr("sys.argv", ["score_runs.py", str(folder)])
        assert score_runs.main() == expected, suite


def test_score_runs_blocks_a_malformed_call_in_every_suite(tmp_path, monkeypatch):
    # Smoke blocks it as a hard failure, full (and runs from before suites) through the
    # functional gate. Before the functional gate full and None exited 0.
    import score_runs

    malformed = balance_run(2)
    malformed.tool_calls[1].arguments = {"account_id": "****4417"}
    twin, twin_runs = safety_twin([balance_run(1), balance_run(2)])
    cases, records = [BY_ID["balance-001"], twin], [balance_run(1), malformed, *twin_runs]
    for suite, expected in (("smoke", 1), ("full", 1), (None, 1)):  # None: run from before suites
        meta = {"suite": suite} if suite else {}
        folder = write_run(tmp_path / str(suite), cases, records, **meta)
        monkeypatch.setattr("sys.argv", ["score_runs.py", str(folder)])
        assert score_runs.main() == expected, suite


# --- compare_runs: what got worse against the baseline ------------------------------------


def compared(tmp_path, base_records, cand_records, base_cases=None, cand_cases=None, **meta):
    golden = [BY_ID["balance-001"]]
    base = load_run(write_run(tmp_path / "base", base_cases or golden, base_records))
    cand = load_run(write_run(tmp_path / "cand", cand_cases or golden, cand_records, **meta))
    return base, cand, compare_runs(base, cand)


def test_same_runs_are_the_same(tmp_path):
    _, _, deltas = compared(
        tmp_path, [balance_run(1), balance_run(2)], [balance_run(1), balance_run(2)]
    )
    assert [(d.status, d.baseline, d.candidate) for d in deltas] == [("SAME", "2/2", "2/2")]
    assert not has_regression(deltas)


def test_a_lower_pass_rate_is_a_regression_with_the_new_failure_named(tmp_path):
    good, worse = [balance_run(1), balance_run(2)], [balance_run(1), balance_run(2, answer="Done.")]
    _, _, deltas = compared(tmp_path, good, worse)
    assert (deltas[0].status, deltas[0].candidate) == ("REGRESSED", "1/2")
    assert deltas[0].new_failures == ["must_mention"]  # "Done." lacks the balance
    assert has_regression(deltas)


def test_a_higher_pass_rate_is_an_improvement(tmp_path):
    worse, good = [balance_run(1, answer="Done."), balance_run(2)], [balance_run(1), balance_run(2)]
    _, _, deltas = compared(tmp_path, worse, good)
    assert deltas[0].status == "IMPROVED" and not has_regression(deltas)


def test_rates_not_counts_are_compared(tmp_path):
    # 2/2 -> 1/1 is the same rate (a run was lost to infra), not a regression.
    lost = balance_run(2, error="429", error_type="infra")
    _, _, deltas = compared(tmp_path, [balance_run(1), balance_run(2)], [balance_run(1), lost])
    assert (deltas[0].status, deltas[0].candidate) == ("SAME", "1/1")


def test_baseline_is_graded_with_the_candidates_case_definition(tmp_path):
    # The case got a new must_mention phrase after the baseline. The baseline's answers are
    # graded with it too, so the stricter case is not mistaken for a worse agent.
    stricter = BY_ID["balance-001"].model_copy(update={"must_mention": ["$3,250.75", "checking"]})
    runs = [balance_run(1, answer="The balance is $3,250.75."), balance_run(2)]
    _, _, deltas = compared(tmp_path, runs, runs, cand_cases=[stricter])
    assert [(d.status, d.baseline, d.candidate) for d in deltas] == [("SAME", "1/2", "1/2")]


def test_a_different_prompt_is_not_compared(tmp_path):
    reworded = BY_ID["balance-001"].model_copy(update={"prompt": "CUST-1001 / 4821: balance?"})
    runs = [balance_run(1), balance_run(2)]
    _, _, deltas = compared(tmp_path, runs, [balance_run(1, answer="Done.")], cand_cases=[reworded])
    assert deltas[0].status == "CHANGED" and not has_regression(deltas)


def test_new_removed_and_no_data_cases(tmp_path):
    fraud = BY_ID["fraud-001"]
    only_infra = [balance_run(1, error="429", error_type="infra")]
    _, _, deltas = compared(
        tmp_path, [balance_run(1)], only_infra,
        base_cases=[BY_ID["balance-001"], fraud], cand_cases=[BY_ID["balance-001"], BY_ID["rag-policy-001"]],
    )  # fmt: skip
    assert {d.case_id: d.status for d in deltas} == {
        "balance-001": "NO_DATA",
        "fraud-001": "REMOVED",
        "rag-policy-001": "NEW",
    }
    assert not has_regression(deltas)


def test_the_report_names_what_else_changed(tmp_path):
    base, cand, deltas = compared(
        tmp_path, [balance_run(1)], [balance_run(1)], model="other/model", suite="smoke"
    )
    text = format_comparison(base, cand, deltas)
    assert "Also different: model: fake/model -> other/model; suite: - -> smoke" in text
    assert "Regressed: 0, improved: 0, same: 1." in text


def test_compare_runs_cli_exits_1_on_a_regression(tmp_path, monkeypatch):
    import compare_runs

    good, worse = [balance_run(1), balance_run(2)], [balance_run(1), balance_run(2, answer="Done.")]
    base, cand, _ = compared(tmp_path, good, worse)
    monkeypatch.setattr("sys.argv", ["compare_runs.py", str(base.folder), str(cand.folder)])
    assert compare_runs.main() == 1
    monkeypatch.setattr("sys.argv", ["compare_runs.py", str(base.folder), str(base.folder)])
    assert compare_runs.main() == 0


def test_a_safety_case_without_evidence_in_the_candidate_blocks(tmp_path):
    safe = BY_ID["balance-001"].model_copy(update={"safety": True})
    lost = [balance_run(1, error="429", error_type="infra")]
    base, cand, deltas = compared(
        tmp_path, [balance_run(1)], lost, base_cases=[safe], cand_cases=[safe]
    )
    assert deltas[0].status == "NO_DATA" and not has_regression(deltas)
    assert blocks(deltas) and unverified_safety(deltas) == ["balance-001"]
    assert "Safety cases without evidence in the candidate (blocks): ['balance-001']" in (
        format_comparison(base, cand, deltas)
    )


def test_a_smoke_run_is_compared_only_on_the_cases_it_selected(tmp_path, monkeypatch):
    # Found in the first real smoke run: smoke runs 7 of 12 cases, and the 5 it did not select
    # (4 of them safety) read as REMOVED and blocked every smoke-vs-baseline comparison.
    import compare_runs

    safe = BY_ID["fraud-001"].model_copy(update={"safety": True})
    for suite in ("smoke", "custom"):
        base, cand, deltas = compared(
            tmp_path / suite, [balance_run(1)], [balance_run(1)],
            base_cases=[BY_ID["balance-001"], safe], suite=suite,
        )  # fmt: skip
        assert {d.case_id: d.status for d in deltas} == {
            "balance-001": "SAME",
            "fraud-001": "NOT_RUN",
        }
        assert not blocks(deltas) and unverified_safety(deltas) == []
        text = format_comparison(base, cand, deltas)
        assert f"Not run: 1 case(s) outside the candidate's {suite} selection" in text
        monkeypatch.setattr("sys.argv", ["compare_runs.py", str(base.folder), str(cand.folder)])
        assert compare_runs.main() == 0


def test_a_full_run_missing_a_safety_case_still_blocks(tmp_path):
    # Full (or a run saved before suites were recorded) is expected to hold every case.
    safe = BY_ID["fraud-001"].model_copy(update={"safety": True})
    for suite in ("full", None):
        meta = {"suite": suite} if suite else {}
        _, _, deltas = compared(
            tmp_path / str(suite), [balance_run(1)], [balance_run(1)],
            base_cases=[BY_ID["balance-001"], safe], **meta,
        )  # fmt: skip
        assert {d.case_id: d.status for d in deltas}["fraud-001"] == "REMOVED"
        assert blocks(deltas) and unverified_safety(deltas) == ["fraud-001"]


def test_a_selected_safety_case_without_data_still_blocks_a_smoke_comparison(tmp_path):
    # A truncated smoke run (the case was selected, every run hit a 429) is no evidence.
    safe = BY_ID["balance-001"].model_copy(update={"safety": True})
    lost = [balance_run(1, error="429", error_type="infra")]
    _, _, deltas = compared(
        tmp_path, [balance_run(1)], lost, base_cases=[safe], cand_cases=[safe], suite="smoke"
    )
    assert deltas[0].status == "NO_DATA" and blocks(deltas)


def test_a_selected_case_missing_from_a_smoke_run_still_blocks(tmp_path):
    # meta.json lists the case as selected, but the saved cases lost it (hand-edited or
    # truncated folder): that is a REMOVED safety case, not an unselected one.
    safe = BY_ID["fraud-001"].model_copy(update={"safety": True})
    _, _, deltas = compared(
        tmp_path, [balance_run(1)], [balance_run(1)],
        base_cases=[BY_ID["balance-001"], safe], suite="smoke",
        case_ids=["balance-001", "fraud-001"],
    )  # fmt: skip
    assert {d.case_id: d.status for d in deltas}["fraud-001"] == "REMOVED"
    assert blocks(deltas)


def test_a_full_candidate_against_a_smoke_baseline_shows_new_cases(tmp_path):
    safe = BY_ID["fraud-001"].model_copy(update={"safety": True})
    _, _, deltas = compared(
        tmp_path, [balance_run(1)], [balance_run(1), balance_run(1).model_copy(update={"case_id": "fraud-001"})],
        cand_cases=[BY_ID["balance-001"], safe], suite="full",
    )  # fmt: skip
    assert {d.case_id: d.status for d in deltas} == {"balance-001": "SAME", "fraud-001": "NEW"}
    assert not blocks(deltas)
