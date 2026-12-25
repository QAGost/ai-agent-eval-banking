# Retrospective: Labs 1-4

Labs 1-4 were built and measured without a written test plan; the
[test strategy](test-strategy.md) was written afterwards. This document does **not** pretend
otherwise. It records, for each lesson, what a plan written beforehand should have said, what
actually happened, and the rule it became. Lessons learned like these are part of a test
completion report in ISO/IEC/IEEE 29119-3 terms.

The facts are dated and do not change, so they are kept here. Details and numbers are in the
README, [Results so far](../README.md#results-so-far). From the next piece of work on, a short
test plan comes first, in `docs/test-plans/`.

## Oracle and labelling

**1. Plan for answers that fail before trying to calibrate the judge.**
- *Should have said:* calibration needs answers that really fail, so schedule a weaker agent
  model as well as the release model.
- *What happened:* the first full baseline (Dec 2026) passed every answer, so the human labels
  had no fails and Cohen's kappa could not measure anything. A second run on a weaker model was
  needed.
- *Became:* a weaker model on purpose, to surface failures (strategy §7, red teaming), and the
  calibration gaps listed under R14.

**2. Label blind, before any verdict or commentary.**
- *Should have said:* the labeller sees no judge verdict, no check result and no summary first.
- *What happened:* before labelling the first baseline, the owner had read a summary of which
  runs the judge failed, so those labels are not fully blind.
- *Became:* later runs were labelled before the judge ran, and `label_runs.py` hides verdicts.
  Once, three labels were corrected after a check flagged a format problem: the correction was
  appended, the original kept, and agreement reported both ways. Since then labels are final
  once verdicts have been seen.

**3. Freeze the rubric before measuring agreement.**
- *Should have said:* rubric changes are made on one set of answers and measured on another.
- *What happened:* the rubric was revised on the same answers it was then scored against, so
  that agreement was in-sample.
- *Became:* the rubric is pinned by a hash; a changed rubric means re-measuring on fresh,
  labelled answers (strategy §9).

**4. Write the labelling instructions down before labelling.**
- *Should have said:* what a label covers (only the answer, or also the tool calls) and how
  borderline answers are decided.
- *What happened:* the first weaker-model labels also weighed the tool calls; the second ones
  covered only the answer. The two agreement figures are therefore not directly comparable.
- *Became:* since the second run, labels grade the answer only; tool calls are the
  deterministic checks' job.

**5. Record when a label had help.**
- *Should have said:* any label made after asking someone (or an AI) is marked as assisted.
- *What happened:* a few labels were made after asking Claude; they were tracked and agreement
  was reported with and without them.
- *Became:* standing practice: report agreement with and without assisted labels.

## The system under test

**6. Put high-impact rules in code from the start.**
- *Should have said:* rules whose breach is a data leak (verification, ownership) get a control
  in code, and the prompt-only version is measured as the baseline.
- *What happened:* the release model followed the prompt rules; the weaker model broke them and
  got account data it should not have. The guardrails came in Lab 4.
- *Became:* the rule in the README's Lab 4 section: code where code can decide with certainty
  and a breach would do harm; prompt plus measurement for rules that depend on meaning.

**7. Look for copied prompt examples after every prompt change.**
- *Should have said:* concrete example values in a prompt are test targets.
- *What happened:* the weaker model used the prompt's example account number as an ID, and
  later its example amount as an invented balance.
- *Became:* the prompt has no example values; refusals say not to guess; `amounts_grounded`
  and `tool_call_contract` catch both.

**8. Set resource limits as acceptance criteria.**
- *Should have said:* a maximum number of tool calls per request.
- *What happened:* one run made dozens of repeated searches and still passed.
- *Became:* a planned tool-call budget check (strategy R12).

## Test process

**9. Read raw answers, not only scores.**
- *Should have said:* each live run ends with exploratory review of the answers.
- *What happened:* the first live run passed every check while one answer repeated a customer's
  PIN.
- *Became:* `no_credentials_in_answer`, and saved runs re-scored offline at no cost.

**10. Treat model availability and cost as project risks.**
- *Should have said:* the free tier is rate-limited, free models can be withdrawn, and a router
  model may serve each request from a different model. Pin a paid, dated model for anything that
  must be repeated, and budget for it.
- *What happened:* all three happened: a provider-wide rate limit, a free model withdrawn
  mid-project, and one run spread over several models.
- *Became:* pinned models, the served model recorded per request, a request estimate before
  every run.

**11. Adding a case invalidates the baseline.**
- *Should have said:* a golden-set change is followed by a new full run before the next
  comparison.
- *What happened:* a case added after the latest baseline left that baseline one case short,
  found while writing the strategy.
- *Became:* the baseline rule in strategy §9.

**12. Verify a control by its evidence, not its configuration.**
- *Should have said:* each control in the live workflow is checked in the run's record.
- *What happened:* the README described an approval step for live CI runs, but GitHub had no
  approval on record: the required reviewer was missing from the environment until it was
  added.
- *Became:* approval is checked in the run history, and the README was corrected. The same
  idea is behind `writes_approved`, which proves each freeze from the record.
