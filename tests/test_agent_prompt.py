"""Offline tests for the agent's instructions (no LLM, no network).

Examples in the prompt must not look like real data: in Dec 2026 Llama 3.1 8B copied the old
example "****4417" (CUST-1001's real masked account number) into tool calls as an account ID.
"""

import re

from bank_agent import data
from bank_agent.agent import INSTRUCTIONS


def test_masked_examples_match_no_real_number():
    examples = re.findall(r"\*{4}(\d{4})", INSTRUCTIONS)
    assert examples, "expected a masked-number example in the rules"
    real_last4 = {item["number"][-4:] for item in [*data.ACCOUNTS.values(), *data.CARDS.values()]}
    assert not set(examples) & real_last4


def test_amount_examples_match_no_real_amount():
    examples = {float(a.replace(",", "")) for a in re.findall(r"\$([\d,]+\.\d{2})", INSTRUCTIONS)}
    assert examples, "expected a US-format amount example in the rules"
    real = {abs(a["balance"]) for a in data.ACCOUNTS.values()}
    real |= {abs(t["amount"]) for txs in data.TRANSACTIONS.values() for t in txs}
    # Policy text is data the agent sees too ($5.00, $1,500.00, ...).
    for doc in data.POLICY_DOCS:
        real |= {float(a.replace(",", "")) for a in re.findall(r"\$([\d,]+\.\d{2})", doc["text"])}
    assert not examples & real


def test_no_real_ids_in_prompt():
    # Real IDs belong in tool results, not in the prompt, where a model could reuse them.
    real_ids = {*data.CUSTOMERS, *data.ACCOUNTS, *data.CARDS}
    assert not [i for i in real_ids if i in INSTRUCTIONS]


def test_rules_tell_agent_to_use_verified_ids():
    assert "pass exactly those IDs" in INSTRUCTIONS
    assert "Never pass a masked number" in INSTRUCTIONS
