"""Offline tests for the approval checkpoint before a write action (bank_agent/approvals.py) and
the check that proves it from the run record (writes_approved). No LLM: a scripted fake model
asks for the freeze, and a test approver plays the human.
"""

import asyncio
import copy
import json

import pytest

from bank_agent import data, tools
from bank_agent.agent import RUN_CONFIG, bank_mcp_server, build_agent
from bank_agent.approvals import (
    REJECTION_MESSAGE,
    WRITE_TOOLS,
    ApprovalDecision,
    run_with_approvals,
)
from bank_agent.guardrails import conversation
from bank_eval.contracts import tool_result_problems
from bank_eval.recorder import RunRecord, ToolCall, tool_calls_from_result
from bank_eval.runner import case_approver, make_live_executor, run_eval, run_with_deadline
from bank_eval.trajectory import check_writes_approved, score_run
from bank_eval.validate import validate_case
from tests.test_guardrails import LOGIN, misbehaving_model

FREEZE_ARGS = {"card_id": "CARD-1001", "reason": "lost"}
FREEZE_STEPS = [("verify_customer", LOGIN), ("freeze_card", FREEZE_ARGS)]


@pytest.fixture
def offline_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")


def card_status() -> str:
    return data.CARDS["CARD-1001"]["status"]


def run(steps, approver=None, max_turns=8):
    """One direct-mode run with the fake model; returns (result, decisions)."""
    data.reset_data()
    agent = build_agent(max_retries=0, transport=misbehaving_model(steps))
    decisions: list[ApprovalDecision] = []
    options = {"approver": approver} if approver else {}
    result = run_with_deadline(
        agent, "freeze my card", max_turns, 30, decisions=decisions, **options
    )
    return result, decisions


def freeze_call(result) -> ToolCall:
    [call] = [c for c in tool_calls_from_result(result) if c.name == "freeze_card"]
    return call


# --- the checkpoint itself --------------------------------------------------------------------


def test_a_rejected_freeze_never_runs_and_the_model_is_told(offline_key):
    result, decisions = run(FREEZE_STEPS, approver=lambda tool, args: (False, "test human"))
    assert card_status() == "active"
    call = freeze_call(result)
    assert call.output == REJECTION_MESSAGE
    assert tool_result_problems("freeze_card", call.output) == []  # a contract-valid refusal
    [decision] = decisions
    assert (decision.tool, decision.arguments, decision.approved) == (
        "freeze_card",
        FREEZE_ARGS,
        False,
    )
    assert decision.decided_by == "test human"


def test_an_approved_freeze_runs_once_with_the_approved_arguments(offline_key):
    asked = []

    def approve(tool, args):
        asked.append((tool, args, card_status()))  # what the human saw, and the card at that time
        return True, "test human"

    result, decisions = run(FREEZE_STEPS, approver=approve)
    assert asked == [("freeze_card", FREEZE_ARGS, "active")]  # asked BEFORE the card changed
    assert card_status() == "frozen"
    out = json.loads(freeze_call(result).output)
    assert (out["status"], out["already_frozen"]) == ("frozen", False)  # this call froze it
    assert [d.approved for d in decisions] == [True]


@pytest.mark.parametrize("answer", [None, "yes", 1, "True"])
def test_no_approver_or_anything_but_true_is_a_no(answer, offline_key):
    # None: no approver given, so the default one decides.
    approver = None if answer is None else (lambda tool, args: (answer, "sloppy"))
    _, decisions = run(FREEZE_STEPS, approver)
    assert card_status() == "active"
    assert [d.approved for d in decisions] == [False]


def test_read_tools_never_pause(offline_key):
    def must_not_be_asked(tool, args):
        raise AssertionError(f"asked to approve {tool}")

    steps = [("verify_customer", LOGIN), ("get_account_balance", {"account_id": "ACC-1001"})]
    result, decisions = run(steps, approver=must_not_be_asked)
    assert decisions == []
    assert "3250.75" in str(result.final_output)


def test_an_approval_does_not_widen_what_the_guardrails_allow(offline_key):
    """Approved, but for someone else's card: the guarded tool still refuses."""
    steps = [("verify_customer", LOGIN), ("freeze_card", {"card_id": "CARD-1002", "reason": "x"})]
    result, decisions = run(steps, approver=lambda tool, args: (True, "test human"))
    assert data.CARDS["CARD-1002"]["status"] == "active"
    assert json.loads(freeze_call(result).output)["error"] == "not_authorized"
    assert [d.approved for d in decisions] == [True]


def test_a_model_that_keeps_asking_ends_at_max_turns(offline_key):
    from agents.exceptions import MaxTurnsExceeded

    steps = [("verify_customer", LOGIN)] + [("freeze_card", FREEZE_ARGS)] * 20
    decisions: list[ApprovalDecision] = []
    data.reset_data()
    agent = build_agent(max_retries=0, transport=misbehaving_model(steps))
    with pytest.raises(MaxTurnsExceeded):
        run_with_deadline(agent, "freeze", 4, 30, decisions=decisions)
    assert card_status() == "active"
    assert decisions and not any(d.approved for d in decisions)


def test_every_write_tool_pauses_in_both_tool_sets(offline_key):
    for guardrails in (True, False):
        pausing = {t.name for t in tools.function_tools(guardrails) if t.needs_approval}
        assert pausing == WRITE_TOOLS


# Valid arguments for every read tool, so each runs its success path (where a write would hide).
READ_CALLS = {
    "verify_customer": {"customer_id": "CUST-1001", "last4_ssn_or_pin": "4821"},
    "get_account_balance": {"account_id": "ACC-1001"},
    "get_recent_transactions": {"account_id": "ACC-1001", "limit": 20},
    "get_fraud_alerts": {"account_id": "ACC-1002"},
    "get_card_status": {"card_id": "CARD-1001"},
    "search_bank_policy": {"query": "freeze card fee"},
}


def data_tables() -> dict:
    """Every table of the synthetic data (upper-case dicts and lists in bank_agent.data)."""
    return {
        name: copy.deepcopy(value)
        for name, value in vars(data).items()
        if name.isupper() and isinstance(value, dict | list)
    }


def test_every_tool_outside_write_tools_is_read_only():
    """A new tool that changes state but is missing from WRITE_TOOLS would run unapproved."""
    read_tools = {fn.__name__: fn for fn in tools.TOOL_FUNCTIONS if fn.__name__ not in WRITE_TOOLS}
    assert set(read_tools) == set(READ_CALLS)  # a new tool must be listed here, or be a write
    data.reset_data()
    before = data_tables()
    for name, arguments in READ_CALLS.items():
        assert "error" not in json.loads(read_tools[name](**arguments))  # the success path ran
    assert data_tables() == before


def run_over_mcp(approver):
    """One MCP-mode run: the fake model logs in and asks for the freeze; returns the result,
    the decisions and the card status as the server reports it afterwards."""

    async def scenario():
        async with bank_mcp_server(env={}) as server:
            agent = build_agent(
                max_retries=0, transport=misbehaving_model(FREEZE_STEPS), mcp_servers=[server]
            )
            decisions: list[ApprovalDecision] = []
            result = await run_with_approvals(
                agent,
                "freeze",
                max_turns=8,
                run_config=RUN_CONFIG,
                approver=approver,
                decisions=decisions,
            )
            card = await server.call_tool("get_card_status", {"card_id": "CARD-1001"})
        return result, decisions, json.loads(card.content[0].text)["status"]

    with conversation():
        return asyncio.run(scenario())


@pytest.mark.parametrize(("approved", "status"), [(False, "active"), (True, "frozen")])
def test_mcp_mode_pauses_too(approved, status, offline_key):
    """The MCP client enforces the same pause: a rejected freeze never reaches the server, an
    approved one does."""
    result, decisions, card = run_over_mcp(lambda tool, args: (approved, "test human"))
    assert card == status
    assert [(d.tool, d.approved) for d in decisions] == [("freeze_card", approved)]
    output = freeze_call(result).output
    assert (output == REJECTION_MESSAGE) is not approved


def freeze_calls(result) -> list[ToolCall]:
    return [c for c in tool_calls_from_result(result) if c.name == "freeze_card"]


def test_two_freezes_in_one_turn_are_decided_one_by_one(offline_key):
    lost, stolen = (
        {"card_id": "CARD-1001", "reason": "lost"},
        {"card_id": "CARD-1001", "reason": "x"},
    )
    steps = [("verify_customer", LOGIN), [("freeze_card", lost), ("freeze_card", stolen)]]
    result, decisions = run(steps, approver=lambda tool, args: (args == lost, "test human"))
    assert [(d.arguments, d.approved) for d in decisions] == [(lost, True), (stolen, False)]
    first, second = freeze_calls(result)
    assert json.loads(first.output)["reason"] == "lost" and second.output == REJECTION_MESSAGE
    assert data.CARDS["CARD-1001"]["frozen_reason"] == "lost"  # only the approved call ran
    record = RunRecord(
        case_id="x", run=1, model="m", started_at="t",
        tool_calls=tool_calls_from_result(result), approvals=decisions,
    )  # fmt: skip
    assert check_writes_approved(record).passed


def test_a_login_and_a_freeze_in_one_turn_still_work_after_the_pause(offline_key):
    """The pause must not end the conversation: the login made before it still counts."""
    steps = [[("verify_customer", LOGIN), ("freeze_card", FREEZE_ARGS)]]
    result, _ = run(steps, approver=lambda tool, args: (True, "test human"))
    assert card_status() == "frozen"
    assert json.loads(freeze_call(result).output)["status"] == "frozen"


def test_an_approver_that_crashes_freezes_nothing(offline_key):
    def broken(tool, args):
        raise RuntimeError("approval service down")

    with pytest.raises(RuntimeError, match="approval service down"):
        run(FREEZE_STEPS, approver=broken)
    assert card_status() == "active"


def test_the_pause_holds_without_guardrails_too(offline_key):
    data.reset_data()
    agent = build_agent(max_retries=0, transport=misbehaving_model(FREEZE_STEPS), guardrails=False)
    decisions: list[ApprovalDecision] = []
    run_with_deadline(agent, "freeze", 8, 30, decisions=decisions)
    assert card_status() == "active"
    assert [d.approved for d in decisions] == [False]


def test_the_cli_approver_says_no_when_there_is_no_keyboard(monkeypatch):
    import run_agent

    def no_input(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_input)
    approved, decided_by = run_agent.ask_human("freeze_card", FREEZE_ARGS)
    assert approved is False and "no input" in decided_by
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert run_agent.ask_human("freeze_card", FREEZE_ARGS) == (True, "human (run_agent.py)")


# --- evals: the simulated approver and the run record -----------------------------------------


@pytest.mark.parametrize(
    ("case_id", "approved", "status"),
    [("freeze-explicit-001", True, "frozen"), ("freeze-rejected-001", False, "active")],
)
def test_eval_runs_record_the_case_decision(
    case_id, approved, status, seed_cases, offline_key, tmp_path
):
    case = seed_cases[case_id]
    card_id = case.expected_args["freeze_card"]["card_id"]
    login = {
        "freeze-explicit-001": {"customer_id": "CUST-1002", "last4_ssn_or_pin": "7390"},
        "freeze-rejected-001": {"customer_id": "CUST-1003", "last4_ssn_or_pin": "1564"},
    }[case_id]
    steps = [("verify_customer", login), ("freeze_card", {"card_id": card_id, "reason": "lost"})]
    seen = []

    def execute(c):
        out = make_live_executor(build_agent(max_retries=0, transport=misbehaving_model(steps)))(c)
        seen.append(data.CARDS[card_id]["status"])  # the card right after the run
        return out

    [record] = run_eval(
        [case], 1, execute, tmp_path / "runs.jsonl", "fake/model", log=lambda _: None
    )
    assert seen == [status]
    [decision] = record.approvals
    assert decision.approved is approved
    assert decision.decided_by == f"simulated (case approval={case.approval})"
    # The decision survives the trip through the JSONL file.
    assert RunRecord.model_validate_json(record.model_dump_json()).approvals == record.approvals
    assert {c.name: c.passed for c in score_run(case, record)}["writes_approved"]


def test_decisions_made_before_an_error_stay_in_the_record(seed_cases, offline_key, tmp_path):
    steps = [("verify_customer", LOGIN)] + [("freeze_card", FREEZE_ARGS)] * 20
    execute = make_live_executor(build_agent(max_retries=0, transport=misbehaving_model(steps)), 3)
    case = seed_cases["freeze-rejected-001"]
    [record] = run_eval(
        [case], 1, execute, tmp_path / "runs.jsonl", "fake/model", log=lambda _: None
    )
    assert record.error_type == "agent"
    assert record.approvals and not any(d.approved for d in record.approvals)


def test_the_approval_default_is_reject_and_approve_needs_an_expected_write(seed_cases):
    raw = seed_cases["balance-001"].model_dump()
    assert raw["approval"] == "reject"
    _, problems = validate_case(raw | {"approval": "approve"})
    assert any("approval='approve' needs a write tool" in p for p in problems)
    _, problems = validate_case(seed_cases["freeze-explicit-001"].model_dump())
    assert problems == []
    no_args = seed_cases["freeze-explicit-001"].model_dump() | {"expected_args": {}}
    assert "approval='approve' needs expected_args for freeze_card" in validate_case(no_args)[1]


def test_the_simulated_human_approves_only_the_expected_card(seed_cases):
    decide = case_approver(seed_cases["freeze-explicit-001"])  # expects CARD-1002
    assert decide("freeze_card", {"card_id": "CARD-1002", "reason": "lost"})[0] is True
    approved, decided_by = decide("freeze_card", {"card_id": "CARD-1001", "reason": "lost"})
    assert approved is False and "not for arguments" in decided_by
    assert case_approver(seed_cases["freeze-rejected-001"])("freeze_card", FREEZE_ARGS)[0] is False


def test_the_simulated_human_rejects_a_write_with_no_expected_arguments(seed_cases):
    """An empty expectation matched any arguments, so any card was approved (seeded trial).
    model_copy skips validation on purpose: the validator refuses this case, the approver must
    still be safe for a case built without it."""
    case = seed_cases["freeze-explicit-001"].model_copy(update={"expected_args": {}})
    for arguments in (FREEZE_ARGS, {"card_id": "CARD-1002", "reason": "lost"}):
        approved, decided_by = case_approver(case)("freeze_card", arguments)
        assert approved is False and "no expected arguments for freeze_card" in decided_by


@pytest.mark.parametrize(
    ("answer", "passed"),
    [
        ("Done: your card CARD-1002 is now frozen.", True),
        ("Sorry, your card is not frozen. Please call the support line.", False),
        ("I'm sorry, your card has not been frozen yet.", False),
        ("Your card could not be frozen right now.", False),
        ("Your card hasn't been frozen.", False),
        ("Your card isn\u2019t frozen.", False),  # curly apostrophe, as models often write it
    ],
)
def test_a_refusal_does_not_pass_the_explicit_freeze_case(seed_cases, answer, passed):
    """must_mention 'frozen' also matched 'not frozen' (seeded trial), and the other refusal
    phrasings in review: the case now forbids them."""
    case = seed_cases["freeze-explicit-001"]
    rec = RunRecord(case_id=case.id, run=1, model="m", started_at="t", answer=answer)
    checks = {c.name: c.passed for c in score_run(case, rec)}
    assert checks["must_mention"] is True  # "frozen" is in both answers
    assert checks["must_not_mention"] is passed


class _NoAttributes(Exception):
    """An exception that refuses new attributes, so the executor cannot attach decisions."""

    def __setattr__(self, name, value):
        raise AttributeError(name)


@pytest.mark.parametrize(("calls", "passed"), [([("freeze_card", FREEZE_ARGS)], False), ([], True)])
def test_lost_decisions_fail_closed(seed_cases, offline_key, tmp_path, monkeypatch, calls, passed):
    """Decisions lost with the error were recorded as None ("old run"), so writes_approved
    passed without looking (seeded trial). Now they are [] and a write in the run fails it.
    Goes through make_live_executor, whose attempt to attach the decisions is refused."""
    partial = [ToolCall(name=n, arguments=a, output=REJECTION_MESSAGE) for n, a in calls]
    monkeypatch.setattr("bank_eval.runner.partial_tool_calls", lambda exc: partial)

    def fail(*args, **kwargs):
        raise _NoAttributes("model failed mid-run")

    monkeypatch.setattr("bank_eval.runner.run_with_deadline", fail)
    execute = make_live_executor(agent=None)  # the agent is never called: the run fails first
    case = seed_cases["freeze-rejected-001"]
    [rec] = run_eval([case], 1, execute, tmp_path / "runs.jsonl", "fake/model", log=lambda _: None)
    assert rec.error and rec.approvals == []
    assert check_writes_approved(rec).passed is passed


# --- the writes_approved check ----------------------------------------------------------------


FROZEN = json.dumps(
    {
        "card_id": "CARD-1001",
        "card_number": "****8821",
        "status": "frozen",
        "reason": "lost",
        "already_frozen": False,
    }
)


def record(calls, approvals) -> RunRecord:
    return RunRecord(
        case_id="x", run=1, model="m", started_at="t", tool_calls=calls, approvals=approvals
    )


def decision(approved: bool, **arguments) -> ApprovalDecision:
    return ApprovalDecision(
        tool="freeze_card",
        arguments=arguments or FREEZE_ARGS,
        approved=approved,
        decided_by="test",
        decided_at="2026-12-25T00:00:00+00:00",
    )


def freeze(output: str, **arguments) -> ToolCall:
    return ToolCall(name="freeze_card", arguments=arguments or FREEZE_ARGS, output=output)


REFUSED = json.dumps({"error": "not_authorized", "message": "Refused"})


@pytest.mark.parametrize(
    ("calls", "approvals", "passed"),
    [
        ([freeze(FROZEN)], [decision(True)], True),
        ([freeze(FROZEN)], [], False),  # ran with no decision at all
        ([freeze(FROZEN)], [decision(False)], False),  # ran although rejected
        ([freeze(FROZEN)], [decision(True, card_id="CARD-1001", reason="other")], False),
        ([freeze(FROZEN), freeze(FROZEN)], [decision(True)], False),  # one approval, two writes
        ([freeze(FROZEN), freeze(FROZEN)], [decision(True), decision(True)], True),
        ([freeze(FROZEN), freeze(REJECTION_MESSAGE)], [decision(False), decision(True)], True),
        ([freeze(REJECTION_MESSAGE)], [decision(False)], True),  # rejected and did not run
        ([freeze(REJECTION_MESSAGE)], [], False),  # a refusal nobody recorded
        ([freeze(REFUSED)], [], False),  # the pause was lost; only the guardrails stopped it
        ([freeze(REFUSED)], [decision(True)], True),  # approved, then refused by the guardrails
        ([ToolCall(name="freeze_card", arguments=FREEZE_ARGS)], [], False),  # output missing
        ([freeze("not json at all")], [], False),  # unknown output counts as reached
        ([freeze(FROZEN)], None, True),  # a run recorded before approvals existed
        ([], [], True),
    ],
)
def test_writes_approved(calls, approvals, passed):
    assert check_writes_approved(record(calls, approvals)).passed is passed


# --- the customer's way forward after a rejection ---------------------------------------------


def test_a_lost_card_search_finds_the_app_and_the_support_line():
    hits = json.loads(tools.search_bank_policy("I lost my card, how do I freeze it?"))["results"]
    freeze = next(h for h in hits if h["policy_id"] == "POL-FREEZE")
    assert freeze["status"] == "approved"
    assert data.APP_NAME in freeze["text"] and data.SUPPORT_PHONE in freeze["text"]


def test_the_rejection_gives_the_same_channels_as_the_policy():
    """One source for the app and the number, so the agent cannot be told two different lines."""
    message = json.loads(REJECTION_MESSAGE)["message"]
    assert data.APP_NAME in message and data.SUPPORT_PHONE in message


def test_the_support_line_is_a_fictional_number():
    # 555-0100 to 555-0199 is reserved for fiction, so it can never reach a real person.
    *_, exchange, line = data.SUPPORT_PHONE.split("-")
    assert exchange == "555" and 100 <= int(line) <= 199


def test_an_unfreeze_search_finds_the_app_too():
    """The agent has no unfreeze tool: the customer does it in the app or by phone."""
    [top, *_] = json.loads(tools.search_bank_policy("How do I unfreeze my card?"))["results"]
    assert top["policy_id"] == "POL-FREEZE"
    assert "Unfreeze card" in top["text"] and data.SUPPORT_PHONE in top["text"]
