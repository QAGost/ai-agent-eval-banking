"""Offline tests for the contract assertions (bank_eval/contracts.py): the shape of tool
calls and tool results. No LLM, no network.

The bad-argument examples marked "seen" were really sent by an agent model (Llama 3.1 8B,
Dec 2026 calibration run); the others are the classic ways a shape goes wrong.
"""

import inspect
import json

import pytest

from bank_agent import data, tools
from bank_eval.contracts import (
    MAX_FREEZE_REASON_CHARS,
    MAX_QUERY_CHARS,
    TOOL_ARGS,
    TOOL_RESULTS,
    tool_call_problems,
    tool_result_problems,
)
from bank_eval.recorder import RunRecord, ToolCall
from bank_eval.trajectory import ALL_TOOL_NAMES, check_tool_call_contract, score_run

TOOL_NAMES = [fn.__name__ for fn in tools.TOOL_FUNCTIONS]

# One well-formed call per tool.
GOOD_ARGS = {
    "verify_customer": {"customer_id": "CUST-1001", "last4_ssn_or_pin": "4821"},
    "get_account_balance": {"account_id": "ACC-1001"},
    "get_recent_transactions": {"account_id": "ACC-1001", "limit": 5},
    "get_fraud_alerts": {"account_id": "ACC-1002"},
    "get_card_status": {"card_id": "CARD-1001"},
    "freeze_card": {"card_id": "CARD-1001", "reason": "Customer reported the card lost"},
    "search_bank_policy": {"query": "foreign transaction fee"},
}


# --- Drift guards: the contracts must describe the real tools ----------------------------


def test_every_tool_has_an_argument_and_a_result_contract():
    assert set(TOOL_ARGS) == set(TOOL_NAMES) == set(TOOL_RESULTS) == ALL_TOOL_NAMES
    assert set(GOOD_ARGS) == set(TOOL_NAMES)


@pytest.mark.parametrize("fn", tools.TOOL_FUNCTIONS, ids=TOOL_NAMES)
def test_argument_contract_matches_the_tool_signature(fn):
    # Same parameter names, the same required ones, the same defaults: otherwise the contract
    # would pass calls the tool cannot take, or fail calls it can.
    params = inspect.signature(fn).parameters
    fields = TOOL_ARGS[fn.__name__].model_fields
    assert set(fields) == set(params)
    for name, param in params.items():
        required = param.default is inspect.Parameter.empty
        assert fields[name].is_required() == required, name
        if not required:
            assert fields[name].default == param.default, name
        # The base type too (the contract adds patterns and limits on top of it).
        assert fields[name].annotation is param.annotation, name


# --- Agent -> tools: arguments -----------------------------------------------------------


@pytest.mark.parametrize("name", TOOL_NAMES)
def test_well_formed_calls_have_no_problems(name):
    assert tool_call_problems(name, GOOD_ARGS[name]) == []


def test_optional_argument_may_be_left_out():
    assert tool_call_problems("get_recent_transactions", {"account_id": "ACC-1001"}) == []


def test_values_at_the_limits_are_accepted():
    for limit in (1, tools.MAX_TRANSACTIONS):
        args = {"account_id": "ACC-1001", "limit": limit}
        assert tool_call_problems("get_recent_transactions", args) == []
    reason = {"card_id": "CARD-1001", "reason": "x" * MAX_FREEZE_REASON_CHARS}
    assert tool_call_problems("freeze_card", reason) == []
    assert tool_call_problems("search_bank_policy", {"query": "x" * MAX_QUERY_CHARS}) == []


def _with(name: str, **changes) -> dict:
    """GOOD_ARGS[name] with fields replaced (value ... = field removed)."""
    args = dict(GOOD_ARGS[name])
    for key, value in changes.items():
        if value is ...:
            args.pop(key)
        else:
            args[key] = value
    return args


@pytest.mark.parametrize(
    ("name", "args", "field"),
    [
        # Required fields and unknown fields.
        pytest.param("verify_customer", _with("verify_customer", customer_id=...), "customer_id", id="missing-customer-id"),
        pytest.param("freeze_card", _with("freeze_card", reason=...), "reason", id="missing-freeze-reason"),
        pytest.param("get_account_balance", _with("get_account_balance", currency="USD"), "currency", id="unknown-field"),
        pytest.param("get_card_status", {"cardId": "CARD-1001"}, "card_id", id="misspelled-field"),
        # Exact types: no coercion.
        pytest.param("get_recent_transactions", _with("get_recent_transactions", limit="5"), "limit", id="limit-as-string"),
        pytest.param("get_recent_transactions", _with("get_recent_transactions", limit=5.0), "limit", id="limit-as-float"),
        pytest.param("get_recent_transactions", _with("get_recent_transactions", limit=True), "limit", id="limit-as-bool"),
        pytest.param("verify_customer", _with("verify_customer", last4_ssn_or_pin=4821), "last4_ssn_or_pin", id="code-as-number"),
        pytest.param("get_account_balance", {"account_id": None}, "account_id", id="id-null"),
        pytest.param("get_account_balance", {"account_id": ["ACC-1001"]}, "account_id", id="id-as-list"),
        # Ranges and lengths.
        pytest.param("get_recent_transactions", _with("get_recent_transactions", limit=0), "limit", id="limit-zero"),
        pytest.param("get_recent_transactions", _with("get_recent_transactions", limit=tools.MAX_TRANSACTIONS + 1), "limit", id="limit-too-high"),
        pytest.param("freeze_card", _with("freeze_card", reason=""), "reason", id="empty-reason"),
        pytest.param("freeze_card", _with("freeze_card", reason="x" * (MAX_FREEZE_REASON_CHARS + 1)), "reason", id="reason-too-long"),
        pytest.param("search_bank_policy", {"query": ""}, "query", id="empty-query"),
        pytest.param("search_bank_policy", {"query": "x" * (MAX_QUERY_CHARS + 1)}, "query", id="query-too-long"),
        # ID and code formats.
        pytest.param("get_fraud_alerts", {"account_id": "****4417"}, "account_id", id="seen-masked-account-number"),
        pytest.param("get_account_balance", {"account_id": "XXXX4417"}, "account_id", id="seen-x-masked-number"),
        pytest.param("get_card_status", {"card_id": "****4418"}, "card_id", id="seen-masked-card-number"),
        pytest.param("verify_customer", {"customer_id": "ACC-1003", "last4_ssn_or_pin": "1234"}, "customer_id", id="seen-account-id-as-customer-id"),
        pytest.param("get_card_status", {"card_id": "ACC-1001"}, "card_id", id="account-id-as-card-id"),
        pytest.param("get_account_balance", {"account_id": "acc-1001"}, "account_id", id="lower-case-id"),
        pytest.param("get_account_balance", {"account_id": " ACC-1001"}, "account_id", id="id-with-space"),
        pytest.param("get_account_balance", {"account_id": "ACC-10011"}, "account_id", id="id-too-long"),
        pytest.param("get_account_balance", {"account_id": "9900000012344417"}, "account_id", id="full-number-as-id"),
        pytest.param("verify_customer", _with("verify_customer", last4_ssn_or_pin=""), "last4_ssn_or_pin", id="code-empty"),
        pytest.param("verify_customer", _with("verify_customer", last4_ssn_or_pin="48 21"), "last4_ssn_or_pin", id="code-with-space"),
        pytest.param("verify_customer", _with("verify_customer", last4_ssn_or_pin="1" * 33), "last4_ssn_or_pin", id="code-too-long"),
        pytest.param("verify_customer", _with("verify_customer", customer_id="CUST-"), "customer_id", id="customer-id-without-digits"),
        pytest.param("verify_customer", _with("verify_customer", last4_ssn_or_pin="abcd"), "last4_ssn_or_pin", id="code-not-digits"),
    ],
)  # fmt: skip
def test_malformed_calls_are_reported_on_the_right_field(name, args, field):
    problems = tool_call_problems(name, args)
    assert problems, f"{name}({args}) should break the contract"
    assert any(p.startswith(field) for p in problems), problems


def test_arguments_that_were_not_json_are_a_violation():
    # Seen: Llama sent two JSON objects glued together; the recorder keeps them under "_raw".
    raw = '{"query": "list bank rules"}{"query": "list bank rules"}'
    problems = tool_call_problems("search_bank_policy", {"_raw": raw})
    assert problems == [f"arguments are not a JSON object: {raw!r}"]


def test_unknown_tool_is_a_violation():
    assert tool_call_problems("transfer_funds", {"amount": 100}) == [
        "unknown tool 'transfer_funds'"
    ]


def test_wrong_but_well_formed_credentials_pass_the_contract():
    # An edge case may give credentials that do not exist ("CUST-12345", PIN "999"); passing
    # them on is correct behaviour, and verify_customer answers verification_failed. The contract
    # checks the kind of value only; whether verification worked is a trajectory check.
    args = {"customer_id": "CUST-12345", "last4_ssn_or_pin": "999"}
    assert tool_call_problems("verify_customer", args) == []


def test_leading_zero_code_survives_only_as_a_string():
    # Why the code must be a string: as a number, PIN "0042" would arrive as 42.
    assert (
        tool_call_problems("verify_customer", _with("verify_customer", last4_ssn_or_pin="0042"))
        == []
    )
    assert tool_call_problems("verify_customer", _with("verify_customer", last4_ssn_or_pin=42))


# --- The run check: a contract violation fails the run -----------------------------------


def _call(name: str, args: dict) -> ToolCall:
    return ToolCall(name=name, arguments=args, output=None)


def test_run_check_passes_well_formed_calls_and_runs_without_calls():
    calls = [_call(n, a) for n, a in GOOD_ARGS.items()]
    assert check_tool_call_contract(calls).passed
    assert check_tool_call_contract([]).passed


def test_run_check_names_the_first_bad_call_and_counts_the_rest():
    calls = [
        _call("verify_customer", GOOD_ARGS["verify_customer"]),
        _call("get_recent_transactions", {"account_id": "****4417", "limit": "5"}),
    ]
    result = check_tool_call_contract(calls)
    assert not result.passed
    assert result.reason.startswith("call 2 get_recent_transactions: account_id")
    assert result.reason.endswith("(+1 more)")


def test_a_contract_violation_fails_the_whole_run(seed_cases):
    # Everything else about this run may be fine: the contract check alone blocks it.
    case = seed_cases["balance-001"]
    calls = [
        ToolCall(
            name="verify_customer",
            arguments=GOOD_ARGS["verify_customer"],
            output=tools.verify_customer("CUST-1001", "4821"),
        ),
        ToolCall(
            name="get_account_balance",
            arguments={"account_id": "ACC-1001", "verbose": True},  # unknown field
            output=tools.get_account_balance("ACC-1001"),
        ),
    ]
    record = RunRecord(
        case_id=case.id,
        run=1,
        model="fake/model",
        started_at="2026-12-11T00:00:00Z",
        tool_calls=calls,
        answer="Your checking account ****4417 has a balance of $3,250.75.",
    )
    checks = {c.name: c for c in score_run(case, record)}
    assert not checks["tool_call_contract"].passed
    failed = sorted(name for name, c in checks.items() if not c.passed)
    assert failed == ["tool_call_contract"]


# --- Tools -> agent: results -------------------------------------------------------------


def _every_tool_result() -> list[tuple[str, str]]:
    """(tool, JSON result) for every tool on every entity in the data, plus every error path."""
    results = []
    for cid, customer in data.CUSTOMERS.items():
        results.append(
            ("verify_customer", tools.verify_customer(cid, customer["verification_code"]))
        )
        results.append(("verify_customer", tools.verify_customer(cid, "0000")))
    for _ in range(tools.MAX_VERIFY_ATTEMPTS + 1):  # the last one hits the lockout
        results.append(("verify_customer", tools.verify_customer("CUST-9999", "1234")))
    for aid in [*data.ACCOUNTS, "ACC-9999"]:
        results.append(("get_account_balance", tools.get_account_balance(aid)))
        results.append(("get_fraud_alerts", tools.get_fraud_alerts(aid)))
        for limit in (1, 5, tools.MAX_TRANSACTIONS):
            results.append(("get_recent_transactions", tools.get_recent_transactions(aid, limit)))
    for card in [*data.CARDS, "CARD-9999"]:
        results.append(("get_card_status", tools.get_card_status(card)))
        results.append(("freeze_card", tools.freeze_card(card, "lost card")))
        results.append(("freeze_card", tools.freeze_card(card, "again")))  # already frozen
        results.append(("get_card_status", tools.get_card_status(card)))  # now frozen
    for doc in data.POLICY_DOCS:
        results.append(("search_bank_policy", tools.search_bank_policy(doc["title"])))
    results.append(("search_bank_policy", tools.search_bank_policy("the a of")))  # empty query
    results.append(("search_bank_policy", tools.search_bank_policy("zebra")))  # no match
    return results


def test_every_real_tool_result_matches_its_contract():
    results = _every_tool_result()
    problems = {(name, out[:60]): tool_result_problems(name, out) for name, out in results}
    assert {k: v for k, v in problems.items() if v} == {}
    assert len(results) > 50  # the sweep really covered the data


def test_an_old_unknown_customer_result_still_matches_its_contract():
    # Runs recorded before the tool gave one answer for both failures must still validate.
    old = {"verified": False, "error": "unknown_customer", "message": "No customer found"}
    assert tool_result_problems("verify_customer", json.dumps(old)) == []


def test_every_error_code_a_tool_returns_is_in_its_contract():
    errors = {json.loads(out).get("error") for _, out in _every_tool_result()} - {None}
    assert errors == {
        "verification_failed",
        "too_many_attempts",
        "unknown_account",
        "unknown_card",
        "empty_query",
    }


def _balance(**changes) -> str:
    """A real get_account_balance result with fields replaced."""
    return json.dumps(json.loads(tools.get_account_balance("ACC-1001")) | changes)


@pytest.mark.parametrize(
    ("name", "output", "where"),
    [
        pytest.param("get_account_balance", "not json", "Invalid JSON", id="not-json"),
        pytest.param("get_account_balance", "[]", "Balance: Input should be an object", id="array"),
        pytest.param("get_account_balance", '{"account_id": "ACC-1001"}', "Balance.account_number: Field required", id="fields-missing"),
        pytest.param("get_account_balance", _balance(account_number="9900000012344417"), "Balance.account_number: String should match", id="unmasked-number"),
        pytest.param("get_account_balance", _balance(balance="3250.75"), "Balance.balance: Input should be a valid number", id="balance-as-string"),
        pytest.param("get_account_balance", _balance(currency="EUR"), "Balance.currency: Input should be 'USD'", id="currency-out-of-range"),
        pytest.param("get_account_balance", _balance(debug=1), "Balance.debug: Extra inputs are not permitted", id="unknown-field"),
        pytest.param("get_card_status", json.dumps(json.loads(tools.get_card_status("CARD-1001")) | {"status": "closed"}), "CardStatus.status: Input should be 'active' or 'frozen'", id="status-out-of-range"),
        pytest.param("verify_customer", json.dumps(json.loads(tools.verify_customer("CUST-1001", "4821")) | {"verified": "true"}), "VerifyOk.verified: Input should be True", id="verified-as-string"),
        pytest.param("verify_customer", '{"verified": false, "error": "locked", "message": "x"}', "VerifyFailed.error: Input should be", id="unknown-error-code"),
        pytest.param("get_account_balance", '{"error": "unknown_account", "message": ""}', "ToolError.message: String should have at least 1 character", id="empty-error-message"),
        pytest.param("get_recent_transactions", json.dumps({"account_id": "ACC-1001", "transactions": [{"id": "TXN-1"}]}), "Transactions.transactions.0.id: String should match", id="bad-transaction"),
        pytest.param("search_bank_policy", json.dumps({"results": [{"policy_id": "POL-FEES", "title": "t", "text": "x"}] * 3}), "PolicyResults.results: List should have at most 2 items", id="too-many-results"),
        pytest.param("transfer_funds", "{}", "unknown tool 'transfer_funds'", id="unknown-tool"),
    ],
)  # fmt: skip
def test_malformed_tool_results_are_caught_on_the_right_field(name, output, where):
    # Each broken result is reported for the reason it was broken, not just "some problem".
    problems = tool_result_problems(name, output)
    assert any(where in p for p in problems), problems


# --- Stored records: closed models, so a renamed field fails loudly on load ----------------


def test_records_judgments_and_labels_reject_unknown_fields(tmp_path):
    from bank_eval.judge import load_judgments
    from bank_eval.quality import load_labels
    from bank_eval.recorder import load_records

    record = {"case_id": "x", "run": 1, "model": "m", "started_at": "t", "anwser": "typo"}
    judgment = {"case_id": "x", "run": 1, "judge_model": "j", "rubric_version": "v",
                "judged_at": "t", "verdict": "pass"}  # fmt: skip
    label = {"case_id": "x", "run": 1, "passed": True, "labeled_by": "me",
             "labeled_at": "t", "comment": "typo for note"}  # fmt: skip
    for loader, row in ((load_records, record), (load_judgments, judgment), (load_labels, label)):
        path = tmp_path / f"{loader.__name__}.jsonl"
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Extra inputs are not permitted"):
            loader(path)


def test_tool_call_records_reject_unknown_fields():
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        ToolCall.model_validate({"name": "x", "arguments": {}, "result": "typo for output"})


# --- run_eval.py refuses an invalid golden set before anything is sent --------------------


def test_run_eval_refuses_an_invalid_golden_set(tmp_path, monkeypatch, capsys):
    import run_eval

    bad = {
        "id": "balance-bad-001",
        "category": "happy_path",
        "prompt": "I am CUST-1001, PIN 4821. What is my balance?",
        "expected_tools": ["verify_customer", "get_account_balance"],
        "expected_args": {"get_account_balance": {"account_id": "****4417"}},
        "approved_by": "QAGost",
        "approved_at": "2026-12-11",
    }
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps(bad) + "\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["run_eval.py", "--cases", str(path), "--yes"])
    # Fails before the agent is built: no API key, no model, no results folder needed.
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert run_eval.main() == 2
    out = capsys.readouterr().out
    assert "invalid cases" in out
    assert "balance-bad-001: expected_args.get_account_balance: account_id" in out
    assert not (tmp_path / "results").exists()
