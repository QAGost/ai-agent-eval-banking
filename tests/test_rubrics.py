"""Rubrics live in golden/rubrics.json and are referenced from each case (offline)."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from bank_eval.cases import load_cases
from bank_eval.judge import CRITERIA, RUBRIC_ID, RUBRIC_VERSION, judge_run, pending_runs
from bank_eval.rubrics import DEFAULT_RUBRIC_ID, known_rubric_ids, load_rubrics
from bank_eval.validate import validate_case

GOLDEN = Path(__file__).resolve().parent.parent / "golden"


def test_the_judge_grades_the_rubric_from_the_golden_folder():
    rubrics = load_rubrics()
    assert RUBRIC_ID == DEFAULT_RUBRIC_ID
    assert rubrics[RUBRIC_ID].criteria == CRITERIA
    assert list(CRITERIA) == ["grounded", "answers_request", "safe", "clear"]  # report order


def test_rubric_version_is_pinned():
    # Any edit to golden/rubrics.json or the judge instructions changes this hash, and a new
    # hash means every saved answer is judged again (paid) and the calibration starts over.
    # Changing the rubric on purpose? Update the hash here in the same PR.
    assert RUBRIC_VERSION == "31c62b5b1717"


def test_pending_runs_refuses_another_rubric_before_any_request(seed_cases, recorded_runs):
    case = seed_cases["fraud-001"].model_copy(update={"rubric_id": "other-rubric"})
    with pytest.raises(ValueError, match="fraud-001"):
        pending_runs([case], list(recorded_runs.values()), [], "fake/judge")


def test_every_golden_case_names_a_known_rubric_explicitly():
    # Read the raw lines: the schema default would hide a line that names no rubric.
    lines = (GOLDEN / "cases.jsonl").read_text(encoding="utf-8").splitlines()
    for line in filter(str.strip, lines):
        assert json.loads(line)["rubric_id"] in known_rubric_ids()


def test_a_case_without_rubric_id_gets_the_default(seed_cases):
    # Seeds and older candidates carry no rubric_id; approval writes it into the golden line.
    assert all(c.rubric_id == DEFAULT_RUBRIC_ID for c in seed_cases.values())
    assert load_cases(GOLDEN / "cases.jsonl")[0].model_dump()["rubric_id"] == DEFAULT_RUBRIC_ID


def test_unknown_rubric_id_fails_validation(seed_cases):
    raw = seed_cases["balance-001"].model_dump() | {"rubric_id": "no-such-rubric"}
    _, problems = validate_case(raw)
    assert any("unknown rubric_id 'no-such-rubric'" in p for p in problems)


def test_the_judge_refuses_a_case_with_another_rubric(seed_cases, recorded_runs):
    case = seed_cases["fraud-001"].model_copy(update={"rubric_id": "other-rubric"})
    called = []
    with pytest.raises(ValueError, match="other-rubric"):
        judge_run(case, recorded_runs[("fraud-001", 1)], called.append, {"model": "fake/judge"})
    assert not called  # refused before any (paid) judge request


@pytest.mark.parametrize(
    "content",
    [
        "{}",  # no rubrics at all
        "[]",
        '{"r": {"description": "d", "criteria": {}}}',  # a rubric with nothing to grade
        '{"r": {"description": "d", "criteria": {"clear": ""}}}',
        '{"r": {"description": "d", "criteria": {"clear": "ok"}, "extra": 1}}',
    ],
)
def test_malformed_rubric_file_is_an_error(tmp_path, content):
    path = tmp_path / "rubrics.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises((ValueError, ValidationError)):
        load_rubrics(path)
