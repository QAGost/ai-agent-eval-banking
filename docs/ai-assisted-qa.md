# AI-assisted QA workflow

[README](../README.md) · [Test strategy](test-strategy.md)

AI is used in two places, and AI output is never trusted unchecked:

- **In the product (Lab 2):** a test-case generator agent proposes evaluation cases (happy
  paths, edge cases, verification bypasses, prompt-injection variants). Candidates are
  schema-validated, sanity-checked against the synthetic data, and **approved by a human**
  before they join the golden set. See [Lab 2](labs/lab2-trajectory.md).
- **In development:** two [Claude Code](https://claude.com/claude-code) subagents with their own
  instructions in [`.claude/agents/`](../.claude/agents/):
  - `test-writer` (runs on a smaller, cheaper model): writes offline pytest tests for new code,
    following [CLAUDE.md](../CLAUDE.md).
  - `reviewer`: reviews every code, test, CI or dependency change against the project rules
    (secrets, synthetic data, masking, offline tests, evaluation rules) before a commit.
    Docs-only changes get a self-check instead, to keep token cost proportional to risk.
    The author and the `reviewer` are both Claude, so they share blind spots: an accepted
    risk, with its mitigations in
    [Roles and independence](test-strategy.md#11-roles-and-independence). From 2026-12-26
    to 2026-12-28, high-risk changes also got a second review from Gemini
    (`gemini-4-hydrogen-high`, pinned) through Google's Antigravity tool. It was dropped
    because the tool's quota kept running out and the review often did not run, which
    weakens independence (see the first trial below). Two trials on the approval-checkpoint
    change (Dec 2026) set the policy:
    - **Three vendors, same brief:** the Claude reviewer's 6 findings all held up; Gemini (via
      Antigravity, its default model then) found the two most serious approval bugs, which the
      Claude reviewer missed.
    - **Seeded faults:** 5 known bugs put back into that change, with the tests, comments and
      README lines that gave them away removed (all tests still passed). The Claude reviewer
      caught about 2.5 of 5 on its default model (Opus) and about 1.5 of 5 on Sonnet, with
      more noise and one false must-fix. Both missed the same two approval-logic bugs, and the
      Opus review stated that the checkpoint failed closed on every path, which was false. So
      Sonnet is not used for reviews. One change, one run per model: evidence, not a benchmark.
    - The trial also found 3 real issues in the current code, fixed in their own PR (#55):
      see [Approval before a write action](labs/lab4-guardrails.md#approval-before-a-write-action).
