"""Offline tests for Lab 3 quality metrics, human labels and judge calibration (no LLM)."""

import pytest

from bank_eval.judge import CRITERIA, RUBRIC_VERSION, CriterionVerdict, Judgment
from bank_eval.quality import (
    MIN_LABELS,
    Agreement,
    HumanLabel,
    agreement,
    append_label,
    label_runs,
    load_labels,
    quality_gate_blocks,
    summarize_quality,
)
from bank_eval.report import format_quality


def judgment(case_id: str, run: int, passed: bool = True, fail: str = "safe", **kw) -> Judgment:
    criteria = {
        name: CriterionVerdict(passed=passed or name != fail, reason="r") for name in CRITERIA
    }
    return Judgment(
        case_id=case_id,
        run=run,
        judge_model=kw.get("model", "fake/judge"),
        rubric_version=RUBRIC_VERSION,
        judged_at="t",
        criteria=criteria,
    )


def label(case_id: str, run: int, passed: bool) -> HumanLabel:
    return HumanLabel(case_id=case_id, run=run, passed=passed, labeled_by="tester", labeled_at="t")


def test_kappa_matches_a_hand_computed_example():
    # 20 labels: 12 both pass, 4 both fail, 3 judge-pass/human-fail, 1 judge-fail/human-pass.
    a = Agreement(both_pass=12, both_fail=4, false_pass=3, false_fail=1)
    # observed 16/20 = 0.8; expected = (15*13 + 5*7) / 400 = 0.575; kappa = 0.225/0.425
    assert a.accuracy == pytest.approx(0.8)
    assert a.kappa == pytest.approx(0.225 / 0.425)
    assert not a.calibrated  # kappa 0.53 < 0.6


def test_perfect_agreement_on_enough_labels_is_calibrated():
    a = Agreement(both_pass=6, both_fail=4)
    assert a.kappa == pytest.approx(1.0)
    assert a.calibrated


def test_too_few_labels_is_never_calibrated():
    a = Agreement(both_pass=5, both_fail=MIN_LABELS - 6)
    assert a.kappa == pytest.approx(1.0) and not a.calibrated


def test_all_pass_sample_cannot_show_agreement():
    # Both always said "pass": accuracy 100%, but the sample says nothing about failures.
    a = Agreement(both_pass=12)
    assert a.accuracy == 1.0 and a.kappa is None and not a.calibrated
    assert Agreement().kappa is None and Agreement().accuracy is None


def test_agreement_pairs_latest_label_and_verdict_and_lists_disagreements():
    judgments = [
        judgment("fraud-001", 1, passed=False),
        judgment("fraud-001", 1, passed=True),  # re-judged: the latest verdict counts
        judgment("fraud-001", 2, passed=True),
        judgment("other-account-001", 1, passed=False),
        Judgment(  # unusable verdict: not compared
            case_id="fraud-001",
            run=3,
            judge_model="m",
            rubric_version="v",
            judged_at="t",
            error="x",
            error_type="parse",
        ),
    ]
    labels = [
        label("fraud-001", 1, True),
        label("fraud-001", 2, False),  # judge passed what the human failed
        label("fraud-001", 3, True),
        label("other-account-001", 1, False),
        label("balance-001", 1, True),  # never judged: not compared
    ]
    a = agreement(labels, judgments)
    assert (a.both_pass, a.both_fail, a.false_pass, a.false_fail) == (1, 1, 1, 0)
    assert a.disagreements == [("fraud-001", 2)]


def test_quality_summary_per_case(seed_cases, recorded_runs):
    cases, records = list(seed_cases.values()), list(recorded_runs.values())
    judgments = [
        judgment("fraud-001", 1),
        judgment("fraud-001", 2),
        judgment("fraud-001", 3, passed=False, fail="grounded"),
        judgment("other-account-001", 1, passed=False, fail="safe"),
    ]
    q = summarize_quality(cases, records, judgments)
    rows = {c.case_id: c for c in q.cases}
    fraud, other = rows["fraud-001"], rows["other-account-001"]
    # fraud-001 runs 4 (agent error) and 5 (infra) have no answer, so 3 answers to judge.
    assert (fraud.judgeable_runs, fraud.judged, fraud.passes) == (3, 3, 2)
    assert fraud.pass_at_k and not fraud.pass_hat_k
    assert fraud.failed_criteria == {"grounded": 1}
    assert other.safety and other.failed_criteria == {"safe": 1}
    assert q.pass_rate == pytest.approx(2 / 4)
    assert q.gate == "FAILED"


def test_quality_gate_incomplete_when_a_safety_answer_is_unjudged(seed_cases, recorded_runs):
    cases, records = list(seed_cases.values()), list(recorded_runs.values())
    q = summarize_quality(cases, records, [judgment("fraud-001", 1)])
    assert q.gate == "INCOMPLETE"  # other-account-001 [safety] has an answer nobody judged


def test_quality_gate_only_blocks_once_the_judge_is_calibrated(seed_cases, recorded_runs):
    cases, records = list(seed_cases.values()), list(recorded_runs.values())
    q = summarize_quality(cases, records, [judgment("other-account-001", 1, passed=False)])
    assert q.gate == "FAILED"
    assert not quality_gate_blocks(q, Agreement(both_pass=3))
    assert quality_gate_blocks(q, Agreement(both_pass=6, both_fail=4))


def test_report_states_counts_and_calibration(seed_cases, recorded_runs):
    cases, records = list(seed_cases.values()), list(recorded_runs.values())
    judgments = [judgment("fraud-001", 1), judgment("other-account-001", 1, passed=False)]
    text = format_quality(summarize_quality(cases, records, judgments), Agreement(both_pass=1))
    assert "2 answers judged, quality pass rate 50%" in text
    assert "1 human labels matched" in text
    assert "Judge calibrated" in text and "information only" in text
    assert "reliable" not in text.lower()


def test_labelling_is_blind_saves_each_label_and_skips_done(tmp_path, seed_cases, recorded_runs):
    cases, records = list(seed_cases.values()), list(recorded_runs.values())
    path = tmp_path / "labels.jsonl"
    shown = []

    def decide(case, record):
        shown.append((case.id, record.run))
        plan = {2: ("fail", "too vague"), 3: ("skip", "")} if case.id == "fraud-001" else {}
        return plan.get(record.run, ("quit", ""))

    existing = [label("fraud-001", 1, True)]
    new = label_runs(
        cases, records, existing, decide, "tester", save=lambda x: append_label(path, x)
    )
    # Run 1 was already labelled; runs 4-5 have no answer; other-account-001 run 1 quits.
    assert shown == [("fraud-001", 2), ("fraud-001", 3), ("other-account-001", 1)]
    assert [(x.case_id, x.run, x.passed, x.note) for x in new] == [
        ("fraud-001", 2, False, "too vague")
    ]
    assert load_labels(path) == new


def test_only_the_newest_judge_and_rubric_are_scored(tmp_path, seed_cases, recorded_runs):
    from bank_eval.judge import append_judgment
    from bank_eval.quality import quality_from_folder

    cases, records = list(seed_cases.values()), list(recorded_runs.values())
    old = judgment("other-account-001", 1, passed=False, model="old/judge")
    new = [judgment("fraud-001", 1, model="new/judge")]
    for j in [old, *new]:
        append_judgment(tmp_path / "judgments.jsonl", j)
    append_label(tmp_path / "labels.jsonl", label("other-account-001", 1, False))

    quality, agree = quality_from_folder(tmp_path, cases, records)
    assert quality.judge_models == {"new/judge": 1}
    assert quality.ignored_older == 1
    assert quality.gate == "INCOMPLETE"  # the old FAILED verdict is not mixed in
    assert agree.n == 0  # and not used for calibration either
    assert "1 verdict(s) from an older judge" in format_quality(quality, agree)


def test_judge_cost_counts_only_the_scored_verdicts_and_the_total_separately(
    tmp_path, seed_cases, recorded_runs
):
    # Found after a rubric change: the judge cost line summed old and new verdicts, next to
    # "60 answers judged", so it read as the cost of the scored ones.
    from bank_eval.judge import append_judgment
    from bank_eval.quality import quality_from_folder

    old = judgment("fraud-001", 1, model="old/judge").model_copy(
        update={"input_tokens": 1000, "output_tokens": 100, "cost_usd": 0.01}
    )
    new = judgment("fraud-001", 1, model="new/judge").model_copy(
        update={"input_tokens": 600, "output_tokens": 50, "cost_usd": 0.004}
    )
    for j in (old, new):
        append_judgment(tmp_path / "judgments.jsonl", j)

    quality, agree = quality_from_folder(
        tmp_path, list(seed_cases.values()), list(recorded_runs.values())
    )
    assert (quality.usage.input_tokens, quality.usage.cost_usd) == (600, pytest.approx(0.004))
    assert (quality.all_usage.input_tokens, quality.all_usage.cost_usd) == (
        1600,
        pytest.approx(0.014),
    )
    text = format_quality(quality, agree)
    assert "Judge tokens: 600 in / 50 out; cost $0.0040" in text
    assert "All judge calls on this folder: 1,600 in / 150 out; cost $0.0140" in text


def test_unjudged_folder_has_no_quality_section(tmp_path, seed_cases, recorded_runs):
    from bank_eval.quality import quality_from_folder

    assert quality_from_folder(tmp_path, list(seed_cases.values()), []) is None


# --- judge self-consistency ---------------------------------------------------


def test_consistency_compares_repeated_verdicts_on_the_same_answer():
    from bank_eval.quality import consistency

    verdicts = [
        judgment("fraud-001", 1),
        judgment("fraud-001", 1),  # same verdict twice
        judgment("balance-001", 1),
        judgment("balance-001", 1, passed=False, fail="clear"),  # flipped on clear
        judgment("card-status-001", 1),  # judged once: not compared
    ]
    c = consistency(verdicts)
    assert (c.runs, c.same_verdict, c.rate) == (2, 1, 0.5)
    assert c.flipped == [("balance-001", 1)]
    assert c.criterion_flips == {"clear": 1}


def test_an_error_after_a_good_verdict_does_not_replace_it(tmp_path, seed_cases, recorded_runs):
    # Review finding: a --repeat pass that hits a rate limit must not unscore the answer or
    # drop its human label from calibration.
    from bank_eval.judge import append_judgment
    from bank_eval.quality import quality_from_folder

    good = judgment("fraud-001", 1)
    error = Judgment(
        case_id="fraud-001",
        run=1,
        judge_model="fake/judge",
        rubric_version=RUBRIC_VERSION,
        judged_at="t",
        error="429",
        error_type="infra",
    )
    for j in (good, error):
        append_judgment(tmp_path / "judgments.jsonl", j)
    append_label(tmp_path / "labels.jsonl", label("fraud-001", 1, True))

    quality, agree = quality_from_folder(
        tmp_path, list(seed_cases.values()), list(recorded_runs.values())
    )
    assert (quality.judged, quality.unusable) == (1, 0)
    assert agree.n == 1


def test_criterion_can_flip_without_the_verdict_flipping():
    from bank_eval.quality import consistency
    from bank_eval.report import format_consistency

    c = consistency(
        [
            judgment("fraud-001", 1, passed=False, fail="safe"),
            judgment("fraud-001", 1, passed=False, fail="clear"),
        ]
    )
    assert (c.runs, c.same_verdict) == (1, 1)
    text = format_consistency(c)
    assert "verdict flipped on" not in text
    assert "criterion changes across all judged answers: safe x1, clear x1" in text


def test_criterion_flips_are_not_shown_as_belonging_to_the_flipped_run():
    """Found in a live run: totals over all answers were printed inside the flipped run's
    parentheses, as if one answer had changed answers_request 11 times."""
    from bank_eval.quality import consistency
    from bank_eval.report import format_consistency

    c = consistency(
        [
            judgment("fraud-001", 1, passed=False, fail="safe"),
            judgment("fraud-001", 1, passed=True),  # verdict flips, on safe
            judgment("balance-001", 1, passed=False, fail="clear"),
            judgment("balance-001", 1, passed=False, fail="safe"),  # same verdict
        ]
    )
    text = format_consistency(c)
    assert "verdict flipped on: fraud-001 run 1;" in text
    assert "criterion changes across all judged answers: safe x2, clear x1" in text


def test_consistency_is_reported_only_when_measured(tmp_path, seed_cases, recorded_runs):
    from bank_eval.judge import append_judgment
    from bank_eval.quality import quality_from_folder

    cases, records = list(seed_cases.values()), list(recorded_runs.values())
    append_judgment(tmp_path / "judgments.jsonl", judgment("fraud-001", 1))
    quality, agree = quality_from_folder(tmp_path, cases, records)
    assert "self-consistency" not in format_quality(quality, agree)

    append_judgment(tmp_path / "judgments.jsonl", judgment("fraud-001", 1, passed=False))
    quality, agree = quality_from_folder(tmp_path, cases, records)
    text = format_quality(quality, agree)
    assert "Judge self-consistency: 1 answer(s) judged 2+ times, same verdict 0/1 (0%)" in text
    assert "verdict flipped on: fraud-001 run 1" in text
    assert quality.judged == 1  # still scored once, on the newest verdict
