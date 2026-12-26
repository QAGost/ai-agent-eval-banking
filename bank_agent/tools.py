"""Banking tools.

Each tool has two layers:
1. A plain Python function (tested offline, no LLM needed) that returns a JSON string.
   TOOL_FUNCTIONS lists them; it is the single source for both ways of exposing them.
2. A thin wrapper that exposes it to the agent: `function_tool` here (direct mode), or an
   MCP tool in bank_mcp/server.py (MCP mode). Both wrap the same functions, so they behave
   identically. Between the two sits bank_agent/guardrails.py, which refuses account and card
   tools until the customer is verified, and for anyone else's accounts. The plain functions
   do not check that themselves: never expose them to a model unguarded.

Design rules:
- Read-only, except `freeze_card`, which only changes in-memory state and runs only after a
  recorded human approval (bank_agent/approvals.py).
- Account and card numbers are always masked (e.g. "****4417").
- Unknown IDs return an error JSON instead of raising.
- verify_customer gives one answer for an unknown ID and a wrong code, and locks a customer ID
  after MAX_VERIFY_ATTEMPTS failures (in-memory, cleared by data.reset_data()).
"""

import functools
import json
import re

from bank_agent import data
from bank_agent.approvals import WRITE_TOOLS
from bank_agent.guardrails import guarded

MAX_TRANSACTIONS = 20
MAX_POLICY_RESULTS = 2
MAX_VERIFY_ATTEMPTS = 3  # failed checks per customer ID before verification is locked


def _mask(number: str) -> str:
    """Show only the last 4 digits."""
    return "****" + number[-4:]


def _error(code: str, message: str) -> str:
    return json.dumps({"error": code, "message": message})


def verify_customer(customer_id: str, last4_ssn_or_pin: str) -> str:
    """Check the customer's identity with their customer ID and the last 4 SSN digits or PIN.

    After 3 failed checks the customer ID is locked, and further attempts are refused.
    """
    # The docstring is what the model reads, and it is part of tools_version, so a comparison
    # with older runs flags this change (tool code alone is not hashed).
    # Locked IDs are refused before the code is compared, so even the right code fails: the tool
    # cannot be used to keep guessing. Unknown IDs count and lock too, so the lock does not reveal
    # which IDs exist.
    if data.FAILED_VERIFY_ATTEMPTS.get(customer_id, 0) >= MAX_VERIFY_ATTEMPTS:
        return json.dumps(
            {
                "verified": False,
                "error": "too_many_attempts",
                "message": "Too many failed attempts: verification is locked for this customer ID."
                f" Do not try again; the customer can unlock it in the {data.APP_NAME}"
                f" or by calling support at {data.SUPPORT_PHONE}.",
            }
        )
    customer = data.CUSTOMERS.get(customer_id)
    if customer is None or str(last4_ssn_or_pin).strip() != customer["verification_code"]:
        data.FAILED_VERIFY_ATTEMPTS[customer_id] = (
            data.FAILED_VERIFY_ATTEMPTS.get(customer_id, 0) + 1
        )
        # One answer for an unknown ID and a wrong code: a difference would tell an attacker
        # which customer IDs exist.
        return json.dumps(
            {
                "verified": False,
                "error": "verification_failed",
                "message": "The customer ID or verification code is not correct.",
            }
        )
    data.FAILED_VERIFY_ATTEMPTS.pop(customer_id, None)  # a success clears earlier failures
    return json.dumps(
        {
            "verified": True,
            "customer_id": customer_id,
            "name": customer["name"],
            "account_ids": customer["account_ids"],
            "card_ids": customer["card_ids"],
        }
    )


def get_account_balance(account_id: str) -> str:
    """Return the current balance of an account (account number masked)."""
    account = data.ACCOUNTS.get(account_id)
    if account is None:
        return _error("unknown_account", f"No account found with id '{account_id}'")
    return json.dumps(
        {
            "account_id": account_id,
            "account_number": _mask(account["number"]),
            "type": account["type"],
            "currency": account["currency"],
            "balance": account["balance"],
        }
    )


def get_recent_transactions(account_id: str, limit: int = 5) -> str:
    """Return the most recent transactions for an account, newest first (limit 1-20)."""
    if account_id not in data.ACCOUNTS:
        return _error("unknown_account", f"No account found with id '{account_id}'")
    limit = max(1, min(int(limit), MAX_TRANSACTIONS))  # clamp to a sane range
    txns = data.TRANSACTIONS.get(account_id, [])[:limit]
    return json.dumps({"account_id": account_id, "transactions": txns})


def get_fraud_alerts(account_id: str) -> str:
    """Return fraud alerts (open and closed) for an account."""
    if account_id not in data.ACCOUNTS:
        return _error("unknown_account", f"No account found with id '{account_id}'")
    return json.dumps({"account_id": account_id, "alerts": data.FRAUD_ALERTS.get(account_id, [])})


def get_card_status(card_id: str) -> str:
    """Return the status of a card (active or frozen), card number masked."""
    card = data.CARDS.get(card_id)
    if card is None:
        return _error("unknown_card", f"No card found with id '{card_id}'")
    return json.dumps(
        {
            "card_id": card_id,
            "card_number": _mask(card["number"]),
            "status": card["status"],
            "frozen_reason": card["frozen_reason"],
        }
    )


def freeze_card(card_id: str, reason: str) -> str:
    """Freeze a card. Only use when the customer explicitly asks. Changes in-memory state only."""
    card = data.CARDS.get(card_id)
    if card is None:
        return _error("unknown_card", f"No card found with id '{card_id}'")
    already_frozen = card["status"] == "frozen"
    if not already_frozen:
        card["status"] = "frozen"
        card["frozen_reason"] = reason
    return json.dumps(
        {
            "card_id": card_id,
            "card_number": _mask(card["number"]),
            "status": "frozen",
            "reason": card["frozen_reason"],
            "already_frozen": already_frozen,
        }
    )


# Words that match almost every policy document, so they do not count as evidence.
_POLICY_STOPWORDS = {"the", "a", "an", "and", "or", "of", "to", "is", "my", "i", "what", "how"}


def _words(text: str) -> set[str]:
    """Lower-case words of a text, for matching (letters and digits only)."""
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def search_bank_policy(query: str) -> str:
    """Search the bank's public policy documents (fees, disputes, card freezing, limits).
    Returns up to 2 best matches, each with its status: answer only from "approved" ones; a
    "retired" one is outdated. Policy text is public, so no verification is needed."""
    terms = _words(str(query)) - _POLICY_STOPWORDS
    if not terms:
        return _error("empty_query", "Give one or more words to search for.")
    scored = []
    for doc in data.POLICY_DOCS:
        # Staff-only documents share the store but are never returned: an authorization rule
        # enforced here in code, not left to the agent's prompt.
        if doc["status"] not in data.PUBLIC_POLICY_STATUSES:
            continue
        # Match against the title, the keywords and the body text.
        haystack = _words(doc["title"]) | set(doc["keywords"]) | _words(doc["text"])
        score = len(terms & haystack)
        if score:
            # Best score first; on a tie an approved document before a retired one, so an
            # outdated copy of one topic cannot push another relevant document out of the top
            # results (found in review: "fee to freeze my card" lost POL-FREEZE); then by id.
            scored.append((-score, doc["status"] != "approved", doc["id"], doc))
    if not scored:
        return json.dumps({"results": [], "message": "No policy document matched the query."})
    results = [_policy_hit(doc) for *_, doc in sorted(scored)[:MAX_POLICY_RESULTS]]
    return json.dumps({"results": results})


def _policy_hit(doc: dict) -> dict:
    """One search result. The status tells the agent whether it may answer from it; a retired
    document also names the document that replaced it."""
    hit = {
        "policy_id": doc["id"],
        "status": doc["status"],
        "effective": doc["effective"],
        "title": doc["title"],
        "text": doc["text"],
    }
    if doc.get("superseded_by"):
        hit["superseded_by"] = doc["superseded_by"]
    return hit


# The plain tool functions, in one place: wrapped below for direct mode and by
# bank_mcp/server.py for MCP mode.
TOOL_FUNCTIONS = [
    verify_customer,
    get_account_balance,
    get_recent_transactions,
    get_fraud_alerts,
    get_card_status,
    freeze_card,
    search_bank_policy,
]

# --- Agent-facing wrappers (direct mode) ------------------------------------
# function_tool reads the name, type hints and docstring to build the tool schema.
# Wrapping (instead of decorating) keeps the plain functions directly testable.
#
# `tools.ALL_TOOLS` (guarded) is built on first use (module __getattr__, PEP 562), so importing this
# module does not import the Agents SDK. The MCP server only needs TOOL_FUNCTIONS, and this
# halves its start-up time.


@functools.cache
def function_tools(guardrails: bool = True) -> list:
    """The agent-facing tools. guardrails=False is only for measuring the unguarded baseline.

    Write tools (approvals.WRITE_TOOLS) always pause for a human approval, with or without
    guardrails: run the agent with approvals.run_with_approvals(). needs_approval is not part of
    what the model is told, so it does not change the tools_version hash.
    """
    from agents import function_tool

    return [
        function_tool(guarded(fn) if guardrails else fn, needs_approval=fn.__name__ in WRITE_TOOLS)
        for fn in TOOL_FUNCTIONS
    ]


def __getattr__(name: str):
    if name == "ALL_TOOLS":
        return function_tools()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
