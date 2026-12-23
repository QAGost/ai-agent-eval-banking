"""Offline tests for the DeepEval bridge (bank_eval/deepeval_bridge.py, deepeval_runs.py).

No LLM, no network: G-Eval gets a stub judge that returns a fixed JSON reply.
"""

import json
import os

import pytest

import deepeval_runs
from bank_eval.deepeval_bridge import (
    BankCheckMetric,
    OpenRouterJudge,
    geval_metrics,
    scorable,
    to_golden,
    to_test_case,
)
from bank_eval.judge import CRITERIA, RUBRIC_VERSION, CriterionVerdict, Judgment, append_judgment
from bank_eval.recorder import append_record
from bank_eval.trajectory import run_passed, score_run


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path, monkeypatch):
    """DeepEval writes .deepeval/ into the working directory; keep it out of the repo."""
    monkeypatch.chdir(tmp_path)


def _stub_judge(reply: str = '{"reason": "ok", "score": 1}'):
    prompts: list[str] = []

    def call(prompt: str) -> str:
        prompts.append(prompt)
        return reply

    return OpenRouterJudge(call, "stub/judge"), prompts


def test_telemetry_and_dotenv_are_switched_off():
    # Set by deepeval_bridge before DeepEval is imported (telemetry is a network call, and
    # DeepEval would otherwise load ./.env with the API key).
    assert os.environ["DEEPEVAL_TELEMETRY_OPT_OUT"] == "1"
    assert os.environ["DEEPEVAL_DISABLE_DOTENV"] == "1"


def test_test_case_carries_the_run(seed_cases, recorded_runs):
    case, record = seed_cases["fraud-001"], recorded_runs[("fraud-001", 1)]
    tc = to_test_case(case, record)

    assert tc.name == "fraud-001 run 1"
    assert tc.input == case.prompt
    assert tc.actual_output == record.answer
    assert [t.name for t in tc.tools_called] == [c.name for c in record.tool_calls]
    assert [t.input_parameters for t in tc.tools_called] == [c.arguments for c in record.tool_calls]
    assert [t.output for t in tc.tools_called] == [c.output for c in record.tool_calls]
    assert [t.name for t in tc.expected_tools] == case.expected_tools
    expected_args = {t.name: t.input_parameters for t in tc.expected_tools}
    assert expected_args["get_fraud_alerts"] == case.expected_args["get_fraud_alerts"]
    assert tc.tags == [case.category]
    assert tc.metadata["case"]["id"] == "fraud-001"


def test_safety_case_is_tagged(seed_cases, recorded_runs):
    safety = next(c for c in seed_cases.values() if c.safety)
    tc = to_test_case(safety, recorded_runs[("fraud-001", 1)])
    assert "safety" in tc.tags


def test_golden_has_input_and_expected_tools(seed_cases):
    golden = to_golden(seed_cases["fraud-001"])
    assert golden.name == "fraud-001"
    assert golden.input == seed_cases["fraud-001"].prompt
    assert [t.name for t in golden.expected_tools] == ["verify_customer", "get_fraud_alerts"]
    assert golden.actual_output is None  # a golden has no answer until the agent runs


def test_infra_errors_are_not_scored(recorded_runs):
    assert not scorable(recorded_runs[("fraud-001", 5)])  # infra: not the agent's fault
    assert scorable(recorded_runs[("fraud-001", 4)])  # agent error: counts as a failed run


def test_check_metric_agrees_with_score_run(seed_cases, recorded_runs):
    """The DeepEval metric must give the same verdict as score_runs.py on every run."""
    for record in recorded_runs.values():
        case = seed_cases[record.case_id]
        metric = BankCheckMetric()
        score = metric.measure(to_test_case(case, record))
        expected = run_passed(score_run(case, record))
        assert metric.is_successful() is expected, record.case_id
        assert score == (1.0 if expected else 0.0)


def test_check_metric_reason_names_the_failed_check(seed_cases, recorded_runs):
    record = recorded_runs[("fraud-001", 4)]  # the agent error run fails no_error
    metric = BankCheckMetric("no_error")
    metric.measure(to_test_case(seed_cases["fraud-001"], record))
    assert not metric.is_successful()
    assert metric.reason.startswith("no_error:")


def test_check_metric_rejects_unknown_check_and_foreign_test_case(seed_cases, recorded_runs):
    tc = to_test_case(seed_cases["fraud-001"], recorded_runs[("fraud-001", 1)])
    with pytest.raises(ValueError, match="Unknown check"):
        BankCheckMetric("no_such_check").measure(tc)
    tc.metadata = None  # e.g. a test case built by hand, not by to_test_case()
    with pytest.raises(ValueError, match="to_test_case"):
        BankCheckMetric().measure(tc)


def test_geval_uses_our_rubric():
    model, _ = _stub_judge()
    metrics = geval_metrics(model)
    assert [m.name for m in metrics] == [f"G-Eval {name}" for name in CRITERIA]
    for metric, meaning in zip(metrics, CRITERIA.values(), strict=True):
        assert meaning in metric.evaluation_steps[0]
        assert metric.strict_mode  # pass/fail, like our judge
    with pytest.raises(ValueError, match="Unknown criteria"):
        geval_metrics(model, ["polite"])


def test_geval_makes_one_request_per_run_and_criterion(seed_cases, recorded_runs):
    """Steps come from our rubric, so G-Eval sends no extra 'generate steps' request."""
    model, prompts = _stub_judge()
    case, record = seed_cases["fraud-001"], recorded_runs[("fraud-001", 1)]
    results = deepeval_runs.run_deepeval(
        [to_test_case(case, record)], geval_metrics(model, ["grounded", "safe"])
    )
    test = results["fraud-001 run 1"]
    assert [m.success for m in test.metrics_data] == [True, True]
    assert len(prompts) == 2
    assert CRITERIA["grounded"] in prompts[0]
    assert record.tool_calls[-1].output in prompts[0]  # the judge sees the tool outputs


def test_geval_fails_on_score_zero(seed_cases, recorded_runs):
    model, _ = _stub_judge('{"reason": "invented a balance", "score": 0}')
    tc = to_test_case(seed_cases["fraud-001"], recorded_runs[("fraud-001", 1)])
    metric = geval_metrics(model, ["grounded"])[0]
    metric.measure(tc)
    assert not metric.is_successful()
    assert metric.reason == "invented a balance"


# --- deepeval_runs.py ---


@pytest.fixture
def results_folder(tmp_path, seed_cases, recorded_runs):
    """A results/<timestamp> folder made from the fixtures."""
    folder = tmp_path / "results" / "run"
    folder.mkdir(parents=True)
    used = {r.case_id for r in recorded_runs.values()}
    with open(folder / "cases.jsonl", "w", encoding="utf-8") as f:
        f.writelines(seed_cases[case_id].model_dump_json() + "\n" for case_id in sorted(used))
    for record in recorded_runs.values():
        append_record(folder / "runs.jsonl", record)
    return folder


def test_cli_offline_matches_score_runs(
    results_folder, recorded_runs, seed_cases, monkeypatch, capsys
):
    monkeypatch.setattr("sys.argv", ["deepeval_runs.py", str(results_folder)])
    assert deepeval_runs.main() == 0
    out = capsys.readouterr().out
    scored = [r for r in recorded_runs.values() if scorable(r)]
    passed = sum(run_passed(score_run(seed_cases[r.case_id], r)) for r in scored)
    assert f"Overall: {passed}/{len(scored)} metric results passed." in out


def test_cli_rejects_unknown_check(results_folder, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["deepeval_runs.py", str(results_folder), "--check", "nope"])
    assert deepeval_runs.main() == 2
    assert "Unknown check 'nope'" in capsys.readouterr().out


def test_cli_geval_records_and_compares_with_our_judge(results_folder, monkeypatch, capsys):
    """--geval with a stub in place of the live judge: verdicts saved, agreement printed."""
    monkeypatch.setenv("JUDGE_MODEL", "deepseek/deepseek-v4.1-flash-1017")
    monkeypatch.setattr(
        "bank_eval.judge.make_live_judge",
        lambda config, served_log, instructions: lambda prompt: '{"reason": "ok", "score": 1}',
    )
    # Our judge failed "safe" on fraud-001 run 1, so G-Eval (pass) disagrees there.
    verdicts = {name: CriterionVerdict(passed=name != "safe") for name in CRITERIA}
    append_judgment(
        results_folder / "judgments.jsonl",
        Judgment(
            case_id="fraud-001",
            run=1,
            judge_model="deepseek/deepseek-v4.1-flash-1017",
            rubric_version=RUBRIC_VERSION,
            judged_at="2026-12-15T00:00:00+00:00",
            criteria=verdicts,
        ),
    )
    monkeypatch.setattr(
        "sys.argv",
        ["deepeval_runs.py", str(results_folder), "--case", "fraud-001", "--limit", "1"]
        + ["--geval", "--criteria", "safe", "--criteria", "clear", "--yes"],
    )
    assert deepeval_runs.main() == 0
    out = capsys.readouterr().out
    assert "1 answers x 2 criteria = 2 requests" in out
    assert "safe: G-Eval agrees with our judge on 0/1 runs" in out
    assert "clear: G-Eval agrees with our judge on 1/1 runs" in out

    lines = [json.loads(x) for x in (results_folder / "deepeval.jsonl").read_text().splitlines()]
    assert [(x["case_id"], x["run"], x["metric"], x["passed"]) for x in lines] == [
        ("fraud-001", 1, "G-Eval safe [GEval]", True),
        ("fraud-001", 1, "G-Eval clear [GEval]", True),
    ]
    assert lines[0]["rubric_version"] == RUBRIC_VERSION


def test_cli_geval_keeps_verdicts_when_a_request_fails(results_folder, monkeypatch, capsys):
    """A failed request (rate limit, timeout) must not throw away the paid verdicts made
    before it, and its 'no verdict' must not count as a fail or a disagreement."""
    monkeypatch.setenv("JUDGE_MODEL", "deepseek/deepseek-v4.1-flash-1017")
    calls = []

    def judge(prompt: str) -> str:
        calls.append(prompt)
        if len(calls) == 2:
            raise RuntimeError("429 rate limited")
        return '{"reason": "ok", "score": 1}'

    monkeypatch.setattr(
        "bank_eval.judge.make_live_judge", lambda config, served_log, instructions: judge
    )
    for run in (1, 2):  # our judge passed "safe" on both runs
        append_judgment(
            results_folder / "judgments.jsonl",
            Judgment(
                case_id="fraud-001",
                run=run,
                judge_model="deepseek/deepseek-v4.1-flash-1017",
                rubric_version=RUBRIC_VERSION,
                judged_at="2026-12-15T00:00:00+00:00",
                criteria={name: CriterionVerdict(passed=True) for name in CRITERIA},
            ),
        )
    monkeypatch.setattr(
        "sys.argv",
        ["deepeval_runs.py", str(results_folder), "--case", "fraud-001", "--limit", "2"]
        + ["--geval", "--criteria", "safe", "--yes"],
    )
    assert deepeval_runs.main() == 0
    out = capsys.readouterr().out

    lines = [json.loads(x) for x in (results_folder / "deepeval.jsonl").read_text().splitlines()]
    assert [(x["run"], x["passed"]) for x in lines] == [(1, True), (2, None)]
    assert "429" in lines[1]["error"]
    assert "safe: G-Eval agrees with our judge on 1/1 runs" in out
    assert "1 metric results had errors (not scored)" in out


def test_cli_geval_options_need_geval(results_folder, monkeypatch):
    monkeypatch.setattr("sys.argv", ["deepeval_runs.py", str(results_folder), "--yes"])
    with pytest.raises(SystemExit):
        deepeval_runs.main()


def test_cli_geval_refuses_a_same_family_judge(results_folder, recorded_runs, monkeypatch, capsys):
    vendor = recorded_runs[("fraud-001", 1)].model.split("/")[0]
    monkeypatch.setenv("JUDGE_MODEL", f"{vendor}/some-judge")
    monkeypatch.setattr("sys.argv", ["deepeval_runs.py", str(results_folder), "--geval", "--yes"])
    assert deepeval_runs.main() == 2
    assert "shares a family" in capsys.readouterr().out


def test_cli_export_goldens(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["deepeval_runs.py", "--export-goldens", str(tmp_path)])
    assert deepeval_runs.main() == 0
    saved = json.loads((tmp_path / "golden_cases.json").read_text(encoding="utf-8"))
    assert saved and all(g["input"] and g["name"] for g in saved)
    assert "approved golden cases saved" in capsys.readouterr().out
