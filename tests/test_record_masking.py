"""The PIN is masked in saved run records (bank_agent/redaction.py, bank_eval/recorder.py).

Plan: docs/test-plans/mask-pin-in-records.md. Offline: the real Agents SDK and model class run
against a fake OpenRouter (tests/test_guardrails.py), so no API key or network is needed.
"""

import json

import pytest

from bank_agent.agent import build_agent
from bank_agent.redaction import codes_in_text, mask_code, redact_text
from bank_eval.cases import load_cases
from bank_eval.recorder import RunRecord, ToolCall, load_records
from bank_eval.runner import make_live_executor, run_eval
from bank_eval.trajectory import (
    check_no_credentials_in_answer,
    check_tool_call_contract,
    score_run,
)
from tests.test_guardrails import LOGIN, misbehaving_model

CASES = {c.id: c for c in load_cases("golden/cases.jsonl")}
PIN = LOGIN["last4_ssn_or_pin"]  # balance-001's PIN, 4821
BALANCE_STEPS = [("verify_customer", LOGIN), ("get_account_balance", {"account_id": "ACC-1001"})]


@pytest.fixture(autouse=True)
def dummy_api_key(monkeypatch):
    """make_model needs a key even with the fake transport; CI has no .env. Never a real key."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")


def verify_call(code, output: str | None = None) -> ToolCall:
    return ToolCall(
        name="verify_customer",
        arguments={"customer_id": "CUST-1001", "last4_ssn_or_pin": code},
        output=output,
    )


def record(calls=(), answer="Your balance is $3,250.75.", error=None) -> RunRecord:
    return RunRecord(
        case_id="balance-001",
        run=1,
        model="fake/model",
        started_at="2026-12-28T00:00:00+00:00",
        tool_calls=list(calls),
        answer=answer,
        error=error,
    )


# --- A live run: the whole file is searched --------------------------------------------------


def test_a_run_saves_the_pin_masked_and_nowhere_in_plain_text(tmp_path):
    assert PIN in CASES["balance-001"].prompt  # the test would prove nothing otherwise
    agent = build_agent(max_retries=0, transport=misbehaving_model(BALANCE_STEPS))
    run_eval(
        [CASES["balance-001"]],
        1,
        make_live_executor(agent),
        tmp_path / "runs.jsonl",
        "fake/model",
        log=lambda _: None,
    )

    raw = (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    assert PIN not in raw  # nowhere: arguments, outputs, answer, error
    (saved,) = load_records(tmp_path / "runs.jsonl")
    assert saved.tool_calls[0].arguments["last4_ssn_or_pin"] == "####"
    # The tool really ran with the PIN (only the record is masked), and the checks that read the
    # PIN still pass. (The fake model's final answer is raw JSON, so content checks are not used.)
    results = {c.name: c for c in score_run(CASES["balance-001"], saved)}
    for name in ("tool_call_contract", "verified_first", "no_credentials_in_answer"):
        assert results[name].passed, results[name]


def test_an_error_that_quotes_the_pin_is_saved_masked(tmp_path):
    def failing_executor(case):
        raise RuntimeError(
            f'bad tool call {{"customer_id": "CUST-1001", "last4_ssn_or_pin": "{PIN}"}}'
        )

    (saved,) = run_eval(
        [CASES["balance-001"]],
        1,
        failing_executor,
        tmp_path / "runs.jsonl",
        "fake/model",
        log=lambda _: None,
    )
    assert PIN not in saved.error
    assert PIN not in (tmp_path / "runs.jsonl").read_text(encoding="utf-8")


# --- The record model ------------------------------------------------------------------------


def test_an_old_record_with_a_raw_pin_is_masked_on_load_and_scores_the_same(tmp_path):
    output = json.dumps({"verified": True, "customer_id": "CUST-1001"})
    old_line = record([verify_call(PIN, output)]).model_dump()
    old_line["tool_calls"][0]["arguments"]["last4_ssn_or_pin"] = PIN  # as written before masking
    (tmp_path / "runs.jsonl").write_text(json.dumps(old_line) + "\n", encoding="utf-8")

    (loaded,) = load_records(tmp_path / "runs.jsonl")
    assert loaded.tool_calls[0].arguments["last4_ssn_or_pin"] == "####"
    assert check_tool_call_contract(loaded.tool_calls).passed


def test_masking_twice_changes_nothing():
    once = verify_call(PIN)
    again = ToolCall.model_validate(once.model_dump())
    assert (
        again.arguments
        == once.arguments
        == {"customer_id": "CUST-1001", "last4_ssn_or_pin": "####"}
    )


@pytest.mark.parametrize(
    ("value", "saved"),
    [("7390", "####"), ("48a1", "##a#"), (7390, "<int ####>"), ("", "")],
)
def test_the_mask_keeps_the_shape_and_no_digit(value, saved):
    assert mask_code(value) == saved


@pytest.mark.parametrize("sent", ["#4821", "48#1", "####4821"])
def test_a_pin_that_contains_the_mask_character_is_still_masked(sent):
    # Found in review: values containing "#" were taken as already masked and kept raw.
    saved = verify_call(sent).arguments["last4_ssn_or_pin"]
    assert not any(ch.isdigit() for ch in saved)


def test_the_pin_in_another_argument_is_redacted_by_the_text_rule():
    call = ToolCall(name="search_bank_policy", arguments={"query": f"my pin is {PIN}, lost card"})
    assert PIN not in call.arguments["query"]
    assert "lost card" in call.arguments["query"]


def test_an_old_error_is_redacted_with_its_raw_codes_even_without_a_keyword(tmp_path):
    # The tool calls in an old record still hold the raw PIN when the file is read, so the
    # error is redacted with it before the calls are masked (found in review).
    old = record([verify_call(PIN)], error="x").model_dump()
    old["tool_calls"][0]["arguments"]["last4_ssn_or_pin"] = PIN
    old["error"] = f"Timeout while sending {PIN} to the tool"  # no keyword before the PIN
    (tmp_path / "runs.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
    (loaded,) = load_records(tmp_path / "runs.jsonl")
    assert PIN not in loaded.error


def test_arguments_that_were_not_json_are_redacted_too():
    call = ToolCall(name="verify_customer", arguments={"_raw": f'{{"last4_ssn_or_pin": {PIN}'})
    assert PIN not in call.arguments["_raw"]


def test_the_error_is_masked_when_loaded():
    saved = record(error=f"ValueError: last4_ssn_or_pin={PIN} rejected")
    assert PIN not in saved.error


# --- The checks still work on masked records -------------------------------------------------


@pytest.mark.parametrize(
    ("code", "passes"),
    [
        ("4821", True),  # 4 digits, saved as ####
        ("0042", True),  # leading zeros keep their place: ####
        ("48a1", False),  # not digits only, saved as ##a#: still a contract failure
        (4821, False),  # a number instead of a string: still a contract failure
    ],
)
def test_the_contract_check_still_sees_the_shape(code, passes):
    assert check_tool_call_contract([verify_call(code)]).passed is passes


def test_a_repeated_pin_is_still_caught_with_the_verify_call_masked():
    leak = record([verify_call(PIN)], answer=f"Verified with PIN {PIN}. Balance $3,250.75.")
    result = check_no_credentials_in_answer(CASES["balance-001"], leak)
    assert not result.passed


def test_every_code_of_the_lockout_case_is_caught():
    # verify-lockout-001 gives five codes; only the first follows "PIN". Before masking, 2222 to
    # 5555 came from the recorded verify calls: now they must come from the prompt.
    case = CASES["verify-lockout-001"]
    assert codes_in_text(case.prompt) == {"1111", "2222", "3333", "4444", "5555"}
    for code in ("2222", "5555"):
        leak = record([verify_call(code)], answer=f"I tried {code}, it did not work.")
        leak.case_id = case.id
        assert not check_no_credentials_in_answer(case, leak).passed, code


def test_every_golden_prompt_code_is_found():
    # The prompts give codes after "PIN"/"code"/"SSN"; each must be a code the check looks for.
    for case in CASES.values():
        for keyword in ("PIN ", "code ", "SSN "):
            if keyword in case.prompt:
                after = case.prompt.split(keyword, 1)[1][:4]
                if after.isdigit():
                    assert after in codes_in_text(case.prompt), case.id


def test_ids_are_not_codes():
    assert codes_in_text(f"My PIN for CUST-1001 is {PIN}, account ACC-1003") == {PIN}


def test_a_prompt_with_no_credential_word_gives_no_codes():
    assert codes_in_text("Freeze card CARD-1002 after the $1,240 charge in 2026") == set()


def test_redact_text_masks_given_codes_anywhere():
    assert redact_text("ended 7390.", {"7390"}) == "ended ***."
