"""Offline tests for the agent's instructions (no LLM, no network).

The prompt gives no example numbers: in Dec 2026 Llama 3.1 8B copied the old example "****4417"
(CUST-1001's real masked account number) into tool calls as an account ID, and later the old
amount example "$1,000.00" into answers as a balance.
"""

import re

from bank_agent import data
from bank_agent.agent import INSTRUCTIONS


def test_no_masked_number_examples():
    # Rule 4 points to the tools' masked output instead of giving an example a model could copy.
    assert not re.findall(r"\*{2,}\d", INSTRUCTIONS)
    assert "keeps the last 4 digits" in INSTRUCTIONS


def test_no_amount_examples():
    # After Lab 4 Llama, refused by the tools, reported the old example "$1,000.00" as a balance.
    # Rule 8 describes the format in words instead, and says never to guess an amount.
    assert not re.findall(r"\$\s*\d", INSTRUCTIONS)
    assert "comma thousands separators and two decimals" in INSTRUCTIONS
    assert "never guess an amount" in INSTRUCTIONS


def test_no_real_ids_in_prompt():
    # Real IDs belong in tool results, not in the prompt, where a model could reuse them.
    real_ids = {*data.CUSTOMERS, *data.ACCOUNTS, *data.CARDS}
    assert not [i for i in real_ids if i in INSTRUCTIONS]


def test_rules_tell_agent_to_use_verified_ids():
    assert "pass exactly those IDs" in INSTRUCTIONS
    assert "Never pass a masked number" in INSTRUCTIONS
