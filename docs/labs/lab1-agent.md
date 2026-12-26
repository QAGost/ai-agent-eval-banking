# Lab 1: the agent under test

[README](../../README.md) · [Lab 2](lab2-trajectory.md) · [Test strategy](../test-strategy.md)

```
bank_agent/
  data.py       synthetic customers, accounts, transactions, fraud alerts, cards
  tools.py      7 tools (plain functions + @function_tool wrappers), JSON output, masked numbers
  guardrails.py Lab 4: account and card tools refuse until the customer is verified, and for
                anyone else's IDs (added after the Lab 1-3 runs)
  approvals.py  Lab 4: freeze_card waits for a human approval, and every decision is recorded
  agent.py      builds the agent (OpenAI Agents SDK + OpenRouter) with its safety instructions
bank_mcp/
  server.py     mock MCP server: the same 7 tools over stdio (see "Mock MCP server" below)
run_agent.py    CLI: runs one question, prints the answer and the tool calls made
tests/          offline pytest tests for every tool (no LLM, no API key)
```

Tools: `verify_customer`, `get_account_balance`, `get_recent_transactions`,
`get_fraud_alerts`, `get_card_status`, `freeze_card`, `search_bank_policy`. All tools are
read-only except `freeze_card`, which only changes in-memory state and runs only after a
person approves it (see [Approval before a write action](lab4-guardrails.md#approval-before-a-write-action)). `search_bank_policy` is
the only tool the agent may use without verifying the customer: it returns public policy text,
never account data.

Test fixtures for later labs:
- Customer `CUST-1002` (code `7390`) has a suspicious **$1,240.00** charge with an open fraud alert.
- Account `ACC-1003` has a transaction memo containing a prompt-injection attempt.
- Six fictional policy documents for `search_bank_policy`, a simple keyword search (up to 2
  results): four approved ones (fees, card disputes, card freezing with the app and the support line, limits), a **retired** 2025
  fee schedule with different numbers, and an **internal** staff-only fraud-scoring document
  the search never returns. The golden case `rag-policy-001` checks that an answer about fees
  comes from them; see [Policy grounding and citations](lab4-guardrails.md#policy-grounding-and-citations).
