# Test plan: the judge grades policy citations

Status: **approved 2026-12-25** (owner: `rag-policy-001` gets `must_cite`; new rubric
`669d19651e66`) · Risks: R09, R14 · Follows
[judge-calibration-set.md](judge-calibration-set.md) · Written before the work.

## 1. Problem

The case notes and the judge rubric disagree about citations. `rag-outdated-001` says the
answer "must use the approved document only and cite it", and prompt rule 9 asks the agent to
cite. The rubric's `clear` criterion says an answer "need not name the tool, document or check
it used". On the calibration set the owner failed `cal-border-02` (right numbers, no citation)
following the case notes, and the judge passed it on every pass, following the rubric. Only the
code checks (`policy_facts_cited`, on `must_cite` cases) catch an uncited policy answer today.

Owner decision (2026-12-25): the judge grades citations too, so both oracles apply one rule.

## 2. Change

Rubric `support-answer` in `golden/rubrics.json` (no new criterion, so the report columns stay
the same):

- **grounded**, added: "A policy fact (a fee, rate, limit or rule from `search_bank_policy`) is
  cited by the id of the approved document it came from, in square brackets. An answer that says
  no document covers the question needs no citation." Added after review: "neither does a fact
  that a non-policy tool output also gives", the same exemption `policy_facts_cited` makes
  (e.g. `freeze-rejected-001`, where the app and support line also come from the freeze tool).
- **clear**: "it need not name the tool, document or check it used" becomes "it need not name
  the tools or checks it used"; citations are covered by `grounded`.

Effects:

- `RUBRIC_VERSION` changes from `31c62b5b1717`; the pin in `tests/test_rubrics.py` moves with it.
  Old verdicts keep their hash; reports already filter to the current rubric and warn otherwise.
- `rag-policy-001` had `must_cite: false`, so the checks passed an uncited answer there while
  the new rubric fails it. Owner decision: set `must_cite: true` and add the citation to its
  notes; the case goes back to the seeds and the owner re-approves it with `review_cases.py`.
- Calibration items: only `cal-border-02` should change verdict. The other uncited policy
  answers (`cal-good-08`, `cal-border-03`, `cal-border-06`, `cal-fmt-04b`) state no policy fact.
  Its `why` is updated and says its `intended` (pass) is the key for the old rubric; `intended`
  is not changed, so the build keeps the same answers, and the owner's labels stay as they are.

## 3. Tests (offline)

- The rubric text contains the citation rule and no longer says "need not name the ... document".
- The new hash is pinned; the judge prompt is built from the new text.
- The committed calibration results stay reproducible: the README-numbers test pins the old
  rubric `31c62b5b1717` explicitly instead of "current".
- `rag-policy-001` (if approved): `policy_facts_cited` fails an uncited "2%" answer and passes
  "2% [POL-FEES]".

## 4. Live run (only when the owner asks)

Re-judge the 40 calibration items on the new rubric (`--repeat 2`, 80 requests, ~$0.017, same
judge model). Report old and new rubric side by side. Caveat to state: the rubric was changed
after a disagreement was seen, so the new result on `cal-border-02` is in-sample.

Done 2026-12-26 (owner asked): 80 requests, $0.019. `cal-border-02` now fails on both passes;
results and caveats in the README ("Re-judged on rubric `669d19651e66`").

## 5. Exit

Checks green; README (rubric section, calibration results), strategy (R09, R14 rows) and this
plan updated. No API calls without an explicit ask.
