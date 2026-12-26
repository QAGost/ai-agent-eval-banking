"""Guardrails in code: who may use which tool, decided outside the model.

The agent's prompt says "verify first" and "only the customer's own accounts", but a prompt is
a request, not a control: in the Dec 2026 Llama runs the model gave out balances to people who
had not logged in. Here the same two rules are enforced where the data is:

1. Account and card tools refuse until verify_customer has succeeded in this conversation.
2. After that, they work only for the verified customer's own accounts and cards.

It fails closed: no conversation, an unknown tool or an unknown ID all mean "refused". The
refusal is the same whether or not the ID exists, so IDs cannot be probed. Names, docstrings
and signatures are kept, so the model sees exactly the same tools with or without guardrails.

Not covered here: whether the customer really asked for a freeze (the model decides that) and
what the model writes in its answer. Repeated PIN guesses are limited in verify_customer itself
(bank_agent/tools.py), because the lock is per customer ID, not per conversation.
"""

import functools
import inspect
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from bank_agent import data

VERIFY_TOOL = "verify_customer"
PUBLIC_TOOLS = {"search_bank_policy"}  # public policy text, no customer data
# tool -> (its ID argument, the customer field listing the IDs they own)
PROTECTED_TOOLS = {
    "get_account_balance": ("account_id", "account_ids"),
    "get_recent_transactions": ("account_id", "account_ids"),
    "get_fraud_alerts": ("account_id", "account_ids"),
    "get_card_status": ("card_id", "card_ids"),
    "freeze_card": ("card_id", "card_ids"),
}


@dataclass
class Session:
    """What one conversation has proved about the customer."""

    customer_id: str | None = None  # set only by a successful verify_customer


# The current conversation. A context variable, not a global: each agent run gets its own, also
# when runs overlap, and the SDK's tool threads see the same Session object.
_current: ContextVar[Session | None] = ContextVar("bank_session", default=None)


@contextmanager
def conversation() -> Iterator[Session]:
    """Start a new, unverified conversation. Wrap every agent run in this."""
    token = _current.set(Session())
    try:
        yield _current.get()
    finally:
        _current.reset(token)


def _refuse(code: str, message: str) -> str:
    return json.dumps({"error": code, "message": message})


def guarded(
    fn: Callable[..., str], get_session: Callable[[], Session | None] = _current.get
) -> Callable[..., str]:
    """Wrap one tool function with the two rules.

    get_session: where the conversation's Session comes from (the MCP server passes its own).
    """
    name = fn.__name__
    if name in PUBLIC_TOOLS:
        return fn

    if name == VERIFY_TOOL:

        @functools.wraps(fn)
        def verify(*args, **kwargs) -> str:
            result = fn(*args, **kwargs)
            session, out = get_session(), json.loads(result)
            # One customer at a time: a later successful check replaces the earlier customer.
            if session is not None and out.get("verified") is True:
                session.customer_id = out["customer_id"]
            return result

        return verify

    if name not in PROTECTED_TOOLS:
        raise ValueError(f"tool {name!r} has no access rule; add it to bank_agent/guardrails.py")
    id_arg, owned_field = PROTECTED_TOOLS[name]
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def protect(*args, **kwargs) -> str:
        session = get_session()
        if session is None or session.customer_id is None:
            return _refuse(
                "not_verified",
                "Refused: the customer is not verified. Use verify_customer first."
                " No data was returned: do not guess any value.",
            )
        requested = signature.bind(*args, **kwargs).arguments[id_arg]
        if requested not in data.CUSTOMERS[session.customer_id][owned_field]:
            return _refuse(
                "not_authorized",
                f"Refused: this {id_arg} does not belong to the verified customer."
                " Use only the IDs listed in the verify_customer result."
                " No data was returned: do not guess any value.",
            )
        return fn(*args, **kwargs)

    return protect
