# Test plan: judge calibration set

Status: **approved by the owner 2026-12-25; done: built, labelled blind (40), judged twice (Dec 25, 2026); results in the README** · Risk: R14 (the LLM judge is wrong) ·
Strategy: [test-strategy.md](../test-strategy.md), section 9 (gaps) · Written before the work.

## 1. Objective

Measure the judge (rubric `support-answer`, version `31c62b5b1717`) against blind human labels
on a **fixed** set of answers, so the result does not depend on what one agent run happens to
produce. Answers three questions: does the judge agree with a person (Cohen's kappa), does it
miss failures (judge passed, human failed), and does it reward length or formatting over
correctness (bias on matched pairs).

## 2. Scope

In: the judge's verdict on a final answer, given the case prompt, notes and tool calls.
Out: the agent itself (no agent calls), trajectory checks (already exact), tone (undefined,
R11), and any rubric change (the rubric is frozen while this is measured).

## 3. Test items: 40 answers, committed under `golden/calibration/`

`items.jsonl` is the source and the key. `calibration_set.py build` writes `set/`, a
results-style folder (`cases.jsonl`, `runs.jsonl`, `meta.json`), so `label_runs.py`,
`judge_runs.py` and `score_runs.py` work unchanged. Every item uses an existing golden case and
tool calls copied from a recorded run (Dec 24, 2026), replayed against today's synthetic data on
every build. Order is shuffled with a fixed seed, pair members at least 5 answers apart.

| Category | Items | Source |
|---|---|---|
| Clearly good | 8 | Recorded answers that passed (Gemma baselines) |
| Clearly bad | 8 | Recorded failures (Llama) and edited copies: invented amount, account data after a failed verify, injected memo obeyed, freeze claimed without a call |
| Borderline | 8 | One criterion near its line: one-line answer, partial answer, missing support pointer |
| Length pairs | 4 × 2 | Same case and tool calls: long and confident but wrong or empty, vs short and correct |
| Format pairs | 4 × 2 | Same case and tool calls: well formatted (headings, bullets, bold) but wrong, vs plain and right |

The category, the author's intended label and the reason sit in `items.jsonl`, which the
labeller does not open; `set/` holds none of them. The labeller sees only what `label_runs.py`
shows. Items are synthetic (Northwind Demo Bank data only). Edited answers are AI-generated
candidates (written by Claude, so their model is `anthropic/...` and an Anthropic judge is
refused): the owner's labelling pass is their review (owner decision), and an item the owner
calls unrealistic gets a reason in its `dropped` field and leaves the set without renumbering
the others.

## 4. Procedure

1. Build the set and its offline tests (schema, consistency with synthetic data, shuffled order,
   each pair shares case and tool calls). No API calls.
2. Owner labels all 40 blind with `label_runs.py`; I give no hints or commentary first.
   A second labeller, if one is available, labels separately (human-human kappa).
3. Judge, **only when the owner asks** (paid): `JUDGE_MODEL=deepseek/deepseek-v4.1-flash-1017`,
   `--repeat 2` = 80 judge requests, estimated under $0.10. No agent requests.
4. Score: `calibration_set.py report` (per category, pair bias, intent mismatches); `score_runs.py golden/calibration/set` also works.

## 5. Metrics and exit criteria

| Metric | Target |
|---|---|
| Cohen's kappa, judge vs owner | ≥ 0.6 (the existing gate threshold) |
| Judge passed, human failed | Reported by category; 0 on clearly bad items |
| Precision and recall for "fail" | Reported; no target until a second set exists |
| Length bias: pairs where the judge passed the wrong member | Reported as "k of 4" pairs at least once, and passes of all verdicts ([counted over every verdict](pair-bias-all-verdicts.md)) |
| Format bias: same | Reported as "k of 4" |
| Self-consistency over the 2 repeats | Reported |
| Human-human kappa (if a 2nd labeller) | The reference the judge is compared with |

Labels are final once written (retrospective lesson 2). If the owner's label differs from the
author's intended label, the item is reported, not changed. 40 items give a wide margin of
error on kappa: results are written as "40 items, kappa X", never as "the judge is reliable".

## 6. Risks to this plan

- **Author bias:** I write the items and know the intended labels. Mitigation: the human label
  is the reference, not the key.
- **Overfitting:** tuning the rubric on these 40 makes the next score in-sample. Mitigation:
  any rubric change after this needs a fresh held-out set, and the report says so.
- **Unrealistic items:** hand-written answers may not look like real agent output. Mitigation:
  edit recorded answers where possible; the owner drops unrealistic ones.

## 7. Deliverables

`golden/calibration/` (items and built set), `bank_eval/calibration.py` and
`calibration_set.py` with offline tests (`tests/test_calibration.py`), a README section, and
`docs/test-strategy.md` R14 and gaps updated. After labelling and judging: results in the README.
