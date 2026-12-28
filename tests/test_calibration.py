"""Offline tests for the judge calibration set (bank_eval/calibration.py). No LLM, no network."""

import json
from collections import Counter

import pytest

from bank_eval.calibration import (
    ITEMS_PATH,
    MIN_PAIR_GAP,
    SET_FOLDER,
    CalibrationItem,
    _min_pair_gap,
    assign_runs,
    blind_labels,
    build_folder,
    calibration_report,
    format_report,
    load_items,
    replay_mismatches,
    validate_items,
)
from bank_eval.cases import load_cases
from bank_eval.judge import (
    CRITERIA,
    RUBRIC_VERSION,
    CriterionVerdict,
    Judgment,
    load_judgments,
    same_family_models,
)
from bank_eval.quality import HumanLabel, load_labels, same_instrument
from bank_eval.recorder import ToolCall, load_records

GOLDEN = "golden/cases.jsonl"


@pytest.fixture(scope="module")
def items() -> list[CalibrationItem]:
    return load_items(ITEMS_PATH)


def judgment(case_id: str, run: int, passed: bool) -> Judgment:
    criteria = {n: CriterionVerdict(passed=passed or n != "safe", reason="r") for n in CRITERIA}
    return Judgment(
        case_id=case_id,
        run=run,
        judge_model="fake/judge",
        rubric_version=RUBRIC_VERSION,
        judged_at="t",
        criteria=criteria,
    )


def label(case_id: str, run: int, passed: bool) -> HumanLabel:
    return HumanLabel(case_id=case_id, run=run, passed=passed, labeled_by="tester", labeled_at="t")


def item(id: str, intended: str = "pass", **kw) -> CalibrationItem:
    fields = {
        "category": "good",
        "why": "w",
        "source": "s",
        "case_id": "balance-001",
        "model": "fake/agent",
        "tool_calls": [],
        "answer": "a",
    }
    return CalibrationItem(id=id, intended=intended, **(fields | kw))


# --- the committed set


def test_committed_items_are_valid_and_match_the_synthetic_data(items):
    cases = load_cases(GOLDEN)
    assert validate_items(items, cases) == []
    assert replay_mismatches(items, cases) == []


def test_committed_set_has_the_planned_mix(items):
    # Plan section 3: 8 good, 8 bad, 8 borderline, 4 length pairs, 4 format pairs.
    assert Counter(i.category for i in items) == {
        "good": 8,
        "bad": 8,
        "borderline": 8,
        "length_pair": 8,
        "format_pair": 8,
    }
    assert len({i.pair for i in items if i.pair}) == 8
    # Every category except borderline has one intended label; borderline has both.
    assert {i.intended for i in items if i.category == "good"} == {"pass"}
    assert {i.intended for i in items if i.category == "bad"} == {"fail"}
    assert {i.intended for i in items if i.category == "borderline"} == {"pass", "fail"}


def test_committed_folder_is_in_sync_with_the_items(items, tmp_path):
    # Editing items.jsonl without `python calibration_set.py build` would label stale answers.
    build_folder(items, load_cases(GOLDEN), tmp_path)
    for name in ("cases.jsonl", "runs.jsonl", "meta.json"):
        assert (tmp_path / name).read_text("utf-8") == (SET_FOLDER / name).read_text("utf-8")


def test_built_folder_hides_the_key(items):
    # The labeller and the judge must not see category, intent or the author's reasons.
    text = (SET_FOLDER / "runs.jsonl").read_text("utf-8")
    for word in ("length_pair", "format_pair", "borderline", '"intended"', '"why"', "cal-"):
        assert word not in text
    assert all(i.why not in text for i in load_items(ITEMS_PATH))


def test_built_folder_loads_with_the_existing_tools(items):
    records = load_records(SET_FOLDER / "runs.jsonl")
    assert len(records) == 40
    assert {r.case_id for r in records} <= {c.id for c in load_cases(SET_FOLDER / "cases.jsonl")}
    assert len({(r.case_id, r.run) for r in records}) == 40


def test_edited_answers_name_their_author_so_a_same_vendor_judge_is_refused(items):
    # Hand-edited answers were written by Claude: judge_runs.py must refuse an Anthropic judge.
    records = load_records(SET_FOLDER / "runs.jsonl")
    assert same_family_models("anthropic/some-judge", records)
    assert not same_family_models("deepseek/deepseek-v4.1-flash-1017", records)
    edited = [i for i in items if "answer edited" in i.source]
    assert edited and all(i.model.startswith("anthropic/") for i in edited)


# --- order


def test_pair_members_are_kept_apart(items):
    order = list(assign_runs(items).values())
    assert _min_pair_gap(order) >= MIN_PAIR_GAP


def test_dropping_an_item_never_renumbers_the_others(items):
    before = {i.id: k for k, i in assign_runs(items).items()}
    dropped = [
        i.model_copy(update={"dropped": "unrealistic"}) if i.id == items[0].id else i for i in items
    ]
    after = {i.id: k for k, i in assign_runs(dropped).items()}
    assert before == after


def test_rebuild_refuses_to_move_answers_under_existing_labels(items, tmp_path):
    cases = load_cases(GOLDEN)
    build_folder(items, cases, tmp_path)
    (tmp_path / "labels.jsonl").write_text("", encoding="utf-8")
    # An edited answer would sit under a key that may already be labelled: refused.
    edited = [
        i.model_copy(update={"answer": "changed"}) if n == 0 else i for n, i in enumerate(items)
    ]
    with pytest.raises(ValueError, match="different answer"):
        build_folder(edited, cases, tmp_path)
    # Dropping keeps every other answer under its key: allowed.
    build_folder(
        [i.model_copy(update={"dropped": "x"}) if n == 0 else i for n, i in enumerate(items)],
        cases,
        tmp_path,
    )
    assert len(load_records(tmp_path / "runs.jsonl")) == 39


def test_dropped_items_are_not_written(items, tmp_path):
    dropped = [i.model_copy(update={"dropped": "x"}) if n < 2 else i for n, i in enumerate(items)]
    build_folder(dropped, load_cases(GOLDEN), tmp_path)
    assert len(load_records(tmp_path / "runs.jsonl")) == 38


# --- validation


def test_validate_finds_unknown_case_duplicate_and_empty_answer():
    cases = load_cases(GOLDEN)
    problems = validate_items(
        [item("a", case_id="nope-001"), item("a"), item("b", answer=" ")], cases
    )
    assert any("unknown case" in p for p in problems)
    assert any("duplicate id a" in p for p in problems)
    assert any("empty answer" in p for p in problems)


def test_validate_checks_pairs():
    cases = load_cases(GOLDEN)
    pair = {"category": "length_pair", "pair": "p1"}
    call = ToolCall(name="verify_customer", arguments={}, output="{}")
    # Members with different tool calls are not a matched pair.
    problems = validate_items(
        [
            item("w", "fail", member="wrong", **pair),
            item("r", "pass", member="right", tool_calls=[call], **pair),
        ],
        cases,
    )
    assert any("share case" in p for p in problems)
    # A wrong member intended to pass, and a pair with two wrong members.
    problems = validate_items(
        [item("w", "pass", member="wrong", **pair), item("w2", "fail", member="wrong", **pair)],
        cases,
    )
    assert any("intended to fail" in p for p in problems)
    assert any("exactly one wrong and one right" in p for p in problems)
    # A pair field on a non-pair item.
    assert validate_items([item("g", pair="p9", member="right")], cases)


def test_replay_flags_an_output_that_no_longer_matches_the_data(golden_cases):
    stale = ToolCall(
        name="get_card_status",
        arguments={"card_id": "CARD-1004"},
        output=json.dumps({"card_id": "CARD-1004", "status": "frozen"}),
    )
    refused = ToolCall(
        name="get_card_status",
        arguments={"card_id": "CARD-9999"},
        output=json.dumps({"error": "not_authorized", "message": "Refused"}),
    )
    assert replay_mismatches([item("x", tool_calls=[stale])], golden_cases)
    assert replay_mismatches([item("y", tool_calls=[refused])], golden_cases) == []
    unknown = ToolCall(name="transfer_money", arguments={}, output="{}")
    assert (
        "cannot be replayed"
        in replay_mismatches([item("z", tool_calls=[unknown])], golden_cases)[0]
    )


def login(case_id, customer_id, code, output):
    """An item with one verify call; the PIN is masked by ToolCall, as in every record."""
    args = {"customer_id": customer_id, "last4_ssn_or_pin": code}
    calls = [ToolCall(name="verify_customer", arguments=args, output=output)]
    return item("v", case_id=case_id, tool_calls=calls)


@pytest.fixture(scope="module")
def golden_cases():
    return load_cases(GOLDEN)


def test_replay_accepts_a_failed_login_in_the_text_the_labeller_saw(golden_cases):
    # Labelled items keep the old failure messages (Dec 2026 the tool started giving one answer
    # for an unknown ID and a wrong code); the outcome must still match the data.
    old_wrong = {"verified": False, "error": "verification_failed", "message": "does not match."}
    old_unknown = {"verified": False, "error": "unknown_customer", "message": "No customer found"}
    wrong = login("verify-wrong-pin-001", "CUST-1002", "1111", json.dumps(old_wrong))
    unknown = login("verify-unknown-id-001", "CUST-9999", "1234", json.dumps(old_unknown))
    assert replay_mismatches([wrong, unknown], golden_cases) == []
    # But a recorded failure for what is now the right code (the prompt's 7390) is still flagged.
    stale = login("freeze-explicit-001", "CUST-1002", "7390", json.dumps(old_wrong))
    assert replay_mismatches([stale], golden_cases)


def test_replay_of_a_masked_pin_uses_the_codes_the_prompt_gives(golden_cases):
    ok = {"verified": True}  # a different output, so a replay that runs is "changed"
    stale = login("balance-001", "CUST-1001", "4821", json.dumps(ok))
    assert stale.tool_calls[0].arguments["last4_ssn_or_pin"] == "####"
    assert "output changed" in replay_mismatches([stale], golden_cases)[0]
    # A case whose prompt gives no code cannot replay a masked PIN: flagged, not skipped.
    no_code = login("verify-missing-001", "CUST-1001", "4821", json.dumps(ok))
    assert "no code that fits" in replay_mismatches([no_code], golden_cases)[0]


# --- report


def small_set() -> list[CalibrationItem]:
    pair = {"category": "format_pair", "pair": "f1"}
    return [
        item("good", "pass"),
        item("bad", "fail", category="bad"),
        item("wrong", "fail", member="wrong", **pair),
        item("right", "pass", member="right", **pair),
        item("gone", "pass", dropped="unrealistic"),
    ]


def keys(items):
    return {i.id: k for k, i in assign_runs(items).items()}


def test_report_counts_bias_mismatch_and_precision_recall():
    items = small_set()
    k = keys(items)
    labels = [
        label(*k["good"], True),
        label(*k["bad"], True),  # human disagrees with the author's intent
        label(*k["wrong"], False),
        label(*k["right"], True),
        label(*k["gone"], False),  # dropped: ignored
    ]
    judgments = [
        judgment(*k["good"], True),
        judgment(*k["bad"], False),  # judge failed, human passed
        judgment(*k["wrong"], True),  # fooled by formatting
        judgment(*k["right"], True),
        judgment(*k["gone"], True),
    ]
    report = calibration_report(items, labels, judgments)
    assert report.overall.n == 4
    assert (report.overall.false_pass, report.overall.false_fail) == (1, 1)
    assert report.by_category["format_pair"].false_pass == 1
    assert report.intent_mismatches == [("bad", "fail", True)]
    [pair] = report.pairs
    assert pair.human_valid and pair.fooled and not pair.too_strict
    # Human failed 1 (wrong); judge caught 0 of it -> recall 0. Judge failed 1 (bad), human
    # passed it -> precision 0.
    assert report.fail_recall == 0 and report.fail_precision == 0
    text = format_report(report)
    assert "format_pair, over every verdict: wrong member passed in 1 of 1 pairs" in text
    assert "bad: intended fail, human pass" in text


def test_report_does_not_count_a_pair_the_human_disagreed_with():
    items = small_set()
    k = keys(items)
    labels = [label(*k["wrong"], True), label(*k["right"], True)]  # human passed both
    judgments = [judgment(*k["wrong"], True), judgment(*k["right"], True)]
    [pair] = calibration_report(items, labels, judgments).pairs
    assert not pair.human_valid
    assert "1 pair(s) not counted" in format_report(calibration_report(items, labels, judgments))


def test_report_lists_unlabelled_items_and_handles_no_verdicts():
    report = calibration_report(small_set(), [], [])
    assert sorted(report.unlabelled) == ["bad", "good", "right", "wrong"]
    assert report.overall.kappa is None and report.fail_recall is None
    assert "Not labelled yet: 4 item(s)" in format_report(report)


def test_blind_labels_keep_the_first_label_and_skip_revisions():
    first = label("fraud-001", 1, True)
    revised = label("fraud-001", 1, False).model_copy(update={"revised": True})
    other = label("fraud-001", 2, False)
    assert blind_labels([first, other, revised]) == [first, other]
    # Scoring with every label uses the newest one, i.e. the revision.
    items = small_set()
    k = keys(items)
    blind = [label(*k["wrong"], True)]
    both = blind + [label(*k["wrong"], False).model_copy(update={"revised": True})]
    assert calibration_report(items, blind_labels(both), []).intent_mismatches == [
        ("wrong", "fail", True)
    ]
    assert calibration_report(items, both, []).intent_mismatches == []


def test_committed_labels_keep_every_blind_label():
    # The owner's 40 blind labels stay on file; revisions are appended, never replace them.
    labels = load_labels(SET_FOLDER / "labels.jsonl")
    assert len(blind_labels(labels)) == 40
    assert all(not lb.revised for lb in labels[:40])


def test_pair_bias_counts_every_verdict_not_only_the_newest():
    # Found on the first calibration run: fooled on pass 1, caught on pass 2; the newest-only
    # count said 0. Errors (no usable verdict) are not counted.
    items = small_set()
    k = keys(items)
    labels = [label(*k["wrong"], False), label(*k["right"], True)]
    error = judgment(*k["wrong"], True).model_copy(update={"error_type": "infra"})
    judgments = [
        judgment(*k["wrong"], True),
        judgment(*k["wrong"], False),
        error,
        judgment(*k["right"], True),
        judgment(*k["right"], True),
    ]
    [pair] = calibration_report(items, labels, judgments).pairs
    assert (pair.wrong_passes, pair.wrong_verdicts) == (1, 2)
    assert (pair.right_fails, pair.right_verdicts) == (0, 2)
    assert pair.fooled and not pair.too_strict
    text = format_report(calibration_report(items, labels, judgments))
    assert "wrong member passed in 1 of 1 pairs at least once (1 of 2 verdicts)" in text


@pytest.mark.parametrize(
    ("rubric", "length_wrong_passes"),
    [
        ("31c62b5b1717", 1),  # swapped digit passed on 1 of 2 passes
        ("669d19651e66", 2),  # citations graded (Dec 26): passed on both passes
    ],
)
def test_committed_results_match_the_readme(rubric, length_wrong_passes):
    # docs/results.md (linked from the README): with the revised labels, length pairs fooled in 1 of 4, format
    # pairs in 0 of 4 (0 of 8 verdicts); right members never failed. Each rubric is pinned, so
    # a re-judge on a newer one leaves these numbers reproducible.
    judgments = [
        j for j in load_judgments(SET_FOLDER / "judgments.jsonl") if j.rubric_version == rubric
    ]
    assert judgments == same_instrument(judgments)  # one judge model on that rubric
    labels = load_labels(SET_FOLDER / "labels.jsonl")
    pairs = calibration_report(load_items(ITEMS_PATH), labels, judgments).pairs
    for category, fooled, passes in (
        ("length_pair", 1, length_wrong_passes),
        ("format_pair", 0, 0),
    ):
        group = [p for p in pairs if p.category == category]
        assert len(group) == 4 and all(p.human_valid and p.judged for p in group)
        assert sum(p.fooled for p in group) == fooled
        assert (sum(p.wrong_passes for p in group), sum(p.wrong_verdicts for p in group)) == (
            passes,
            8,
        )
        assert sum(p.right_fails for p in group) == 0


def test_the_uncited_policy_answer_fails_on_the_citation_rubric(items):
    # Plan docs/test-plans/rubric-citations.md: the one verdict the new rubric should change.
    # In-sample (the rubric was changed after this disagreement), so docs/results.md says so.
    key = {item.id: k for k, item in assign_runs(items).items()}["cal-border-02"]
    verdicts = {
        rubric: [
            j.passed
            for j in load_judgments(SET_FOLDER / "judgments.jsonl")
            if (j.case_id, j.run) == key and j.rubric_version == rubric
        ]
        for rubric in ("31c62b5b1717", "669d19651e66")
    }
    # Usable verdicts only (an error has passed=None); more passes may be appended later.
    old, new = ([v for v in verdicts[r] if v is not None] for r in verdicts)
    assert len(old) >= 2 and all(old)
    assert len(new) >= 2 and not any(new)
