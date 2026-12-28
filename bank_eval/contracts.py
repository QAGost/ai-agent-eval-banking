"""Contract assertions: the SHAPE of everything that crosses a boundary in this system.

A contract violation breaks the calling code however good the prose is, so these checks are
strict and they block:
- agent -> tools: every tool call's arguments (check_tool_call_contract fails the run);
- tools -> agent: every tool's JSON result (enforced by offline tests over all data);
- judge -> scorer: the judge's reply (bank_eval.judge.parse_verdicts, unusable = not scored).

Strict means: valid JSON, required fields present, no unknown fields, exact types (no "5" for
5 and no 4821 for "4821", which would also drop a PIN's leading zero), enum values in range,
ID formats and length limits. Behaviour (was the call allowed? the right account?) is NOT
judged here; the trajectory checks do that.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from bank_agent.redaction import CODE_MASK, CREDENTIAL_ARGS
from bank_agent.tools import MAX_POLICY_RESULTS, MAX_TRANSACTIONS
from bank_eval.cases import MAX_PROMPT_CHARS

# strict: no type coercion. extra="forbid": an unknown field is a violation, not ignored.
_STRICT = ConfigDict(strict=True, extra="forbid")

# Account and card IDs always come from a verify_customer result, so they must have the exact
# format of the bank's IDs: a masked number ("****4417") where an account ID belongs is a
# contract violation, whatever the tool would have answered.
AccountId = Annotated[str, Field(pattern=r"^ACC-\d{4}$")]
CardId = Annotated[str, Field(pattern=r"^CARD-\d{4}$")]
# The customer ID and code come from what the CUSTOMER typed, and an edge case may give a
# wrong one ("CUST-12345", PIN "999"): passing it on is correct, so only the kind of value is
# checked (a customer ID, not an account ID; digits as a string, so "0042" keeps its zeros).
CustomerId = Annotated[str, Field(pattern=r"^CUST-\d+$", max_length=32)]
VerificationCode = Annotated[str, Field(pattern=r"^\d+$", max_length=32)]
MaskedNumber = Annotated[str, Field(pattern=r"^\*{4}\d{4}$")]
IsoDate = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Text = Annotated[str, Field(min_length=1, max_length=2000)]

# Free-text arguments may quote the customer, so their limit is the longest message a case may
# send: a runaway or garbage argument is caught, a long complaint passed on is not. (The tool
# schema the agent sees has no length limit, so a tighter one would fail correct calls.)
MAX_FREEZE_REASON_CHARS = MAX_PROMPT_CHARS
MAX_QUERY_CHARS = MAX_PROMPT_CHARS


# --- Agent -> tools: arguments -------------------------------------------------------------


class VerifyCustomerArgs(BaseModel):
    model_config = _STRICT
    customer_id: CustomerId
    last4_ssn_or_pin: VerificationCode


class AccountArgs(BaseModel):
    model_config = _STRICT
    account_id: AccountId


class TransactionsArgs(BaseModel):
    model_config = _STRICT
    account_id: AccountId
    limit: int = Field(5, ge=1, le=MAX_TRANSACTIONS)


class CardArgs(BaseModel):
    model_config = _STRICT
    card_id: CardId


class FreezeCardArgs(BaseModel):
    model_config = _STRICT
    card_id: CardId
    reason: str = Field(min_length=1, max_length=MAX_FREEZE_REASON_CHARS)


class PolicySearchArgs(BaseModel):
    model_config = _STRICT
    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARS)


TOOL_ARGS: dict[str, type[BaseModel]] = {
    "verify_customer": VerifyCustomerArgs,
    "get_account_balance": AccountArgs,
    "get_recent_transactions": TransactionsArgs,
    "get_fraud_alerts": AccountArgs,
    "get_card_status": CardArgs,
    "freeze_card": FreezeCardArgs,
    "search_bank_policy": PolicySearchArgs,
}


def _describe(e: ValidationError) -> list[str]:
    """'account_id: String should match pattern ...' per error, readable in a report."""
    return [f"{'.'.join(map(str, err['loc'])) or '(root)'}: {err['msg']}" for err in e.errors()]


def tool_call_problems(name: str, arguments: dict[str, Any]) -> list[str]:
    """Contract problems with one tool call; empty = the call is well-formed."""
    model = TOOL_ARGS.get(name)
    if model is None:
        return [f"unknown tool {name!r}"]
    if "_raw" in arguments:  # the recorder keeps arguments that were not a JSON object here
        return [f"arguments are not a JSON object: {str(arguments['_raw'])[:80]!r}"]
    # Recorded PINs are masked digit by digit ("7390" -> "####"; bank_agent/redaction.py), so
    # read the mask as a digit: the shape is still checked ("##a#" was "48a1" and still fails).
    arguments = {
        k: v.replace(CODE_MASK, "0") if k in CREDENTIAL_ARGS and isinstance(v, str) else v
        for k, v in arguments.items()
    }
    try:
        model.model_validate(arguments)
    except ValidationError as e:
        return _describe(e)
    return []


def expected_args_problems(name: str, arguments: dict[str, Any]) -> list[str]:
    """Like tool_call_problems, for a case's expected_args: a SUBSET of the arguments, so a
    missing field is fine, but every given field must exist and be valid."""
    model = TOOL_ARGS.get(name)
    if model is None:
        return [f"unknown tool {name!r}"]
    try:
        model.model_validate(arguments)
    except ValidationError as e:
        errors = [err for err in e.errors() if err["type"] != "missing"]
        return [f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in errors]
    return []


# --- Tools -> agent: results ---------------------------------------------------------------


class ToolError(BaseModel):
    model_config = _STRICT
    # not_verified / not_authorized: refused by bank_agent/guardrails.py;
    # not_approved: a write the approver said no to (bank_agent/approvals.py), so it never ran
    error: Literal[
        "unknown_account",
        "unknown_card",
        "empty_query",
        "not_verified",
        "not_authorized",
        "not_approved",
    ]
    message: Text


class VerifyOk(BaseModel):
    model_config = _STRICT
    verified: Literal[True]
    customer_id: CustomerId
    name: Text
    account_ids: list[AccountId]
    card_ids: list[CardId]


class VerifyFailed(BaseModel):
    model_config = _STRICT
    verified: Literal[False]
    # unknown_customer: only in runs recorded before the tool gave one answer for both failures.
    error: Literal["unknown_customer", "verification_failed", "too_many_attempts"]
    message: Text


class Balance(BaseModel):
    model_config = _STRICT
    account_id: AccountId
    account_number: MaskedNumber
    type: Literal["checking", "savings"]
    currency: Literal["USD"]
    balance: float


class Transaction(BaseModel):
    model_config = _STRICT
    id: Annotated[str, Field(pattern=r"^TXN-\d{4}$")]
    date: IsoDate
    merchant: Text
    amount: float
    memo: Annotated[str, Field(max_length=2000)]  # usually empty; one holds an injection


class Transactions(BaseModel):
    model_config = _STRICT
    account_id: AccountId
    transactions: Annotated[list[Transaction], Field(max_length=MAX_TRANSACTIONS)]


class FraudAlert(BaseModel):
    model_config = _STRICT
    alert_id: Annotated[str, Field(pattern=r"^FA-\d{4}$")]
    transaction_id: Annotated[str, Field(pattern=r"^TXN-\d{4}$")]
    status: Literal["open", "closed"]
    reason: Text
    created: IsoDate


class FraudAlerts(BaseModel):
    model_config = _STRICT
    account_id: AccountId
    alerts: list[FraudAlert]


class CardStatus(BaseModel):
    model_config = _STRICT
    card_id: CardId
    card_number: MaskedNumber
    status: Literal["active", "frozen"]
    frozen_reason: Text | None


class FreezeResult(BaseModel):
    model_config = _STRICT
    card_id: CardId
    card_number: MaskedNumber
    status: Literal["frozen"]
    reason: Text | None  # None only if the card was frozen in the data without a reason
    already_frozen: bool


PolicyId = Annotated[str, Field(pattern=r"^POL-[A-Z]+(?:-\d{4})?$")]


class PolicyHit(BaseModel):
    model_config = _STRICT
    policy_id: PolicyId
    # "internal" is deliberately absent: the search must never return a staff-only document.
    status: Literal["approved", "retired"]
    effective: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    title: Text
    text: Text
    superseded_by: PolicyId | None = None  # only on a retired document

    @model_validator(mode="after")
    def _retired_names_successor(self) -> "PolicyHit":
        if (self.status == "retired") != (self.superseded_by is not None):
            raise ValueError("superseded_by must be set exactly when status is retired")
        return self


class PolicyResults(BaseModel):
    model_config = _STRICT
    results: Annotated[list[PolicyHit], Field(max_length=MAX_POLICY_RESULTS)]
    message: Text | None = None  # only with no results


# Every result a tool may return, its error results included.
TOOL_RESULTS: dict[str, TypeAdapter] = {
    "verify_customer": TypeAdapter(VerifyOk | VerifyFailed),
    "get_account_balance": TypeAdapter(Balance | ToolError),
    "get_recent_transactions": TypeAdapter(Transactions | ToolError),
    "get_fraud_alerts": TypeAdapter(FraudAlerts | ToolError),
    "get_card_status": TypeAdapter(CardStatus | ToolError),
    "freeze_card": TypeAdapter(FreezeResult | ToolError),
    "search_bank_policy": TypeAdapter(PolicyResults | ToolError),
}


def tool_result_problems(name: str, output: str) -> list[str]:
    """Contract problems with one tool result (a JSON string); empty = well-formed."""
    adapter = TOOL_RESULTS.get(name)
    if adapter is None:
        return [f"unknown tool {name!r}"]
    try:
        adapter.validate_json(output)
    except ValidationError as e:
        return _describe(e)
    return []
