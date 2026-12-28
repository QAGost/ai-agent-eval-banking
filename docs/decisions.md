# Decision log

Why the framework is built the way it is. One entry per decision, as it stands now; an older
decision is kept only where the change itself taught something. Each entry says **what** was
decided, **why**, how a **real** team would do it differently (or the same), and where the
**evidence** is. Numbers live in [results](results.md), risks in the
[test strategy](test-strategy.md), and the detail of each change in its
[test plan](test-plans/). When a decision changes, its entry changes in the same PR.

## What is evaluated

### D01. Evaluate what the agent did, not only what it said
- **What:** every run is checked on its tool calls (which tools, order, arguments, verification
  first, own data only) as well as on the answer.
- **Why:** an answer can look right after a forbidden call. A keyword check on the reply cannot
  see that the agent read another customer's account first.
- **Real life:** the same. Agent evaluation separates trajectory from final answer.
- **Evidence:** `bank_eval/trajectory.py`; [Lab 2](labs/lab2-trajectory.md).

### D02. Repeated runs, gated on pass^k, never "reliable"
- **What:** each case runs `RUNS_PER_CASE` times (default 5). Reports give pass@k (passed at
  least once) and pass^k (passed every run). Gates use pass^k.
- **Why:** the model is non-deterministic, so one green run proves little. pass@k hides a case
  that fails one run in five, and a customer would meet that failure. Even 5 of 5 is consistent
  with a true pass rate of about 55%, so results say "N runs per case, pass rate X%".
- **Real life:** many more runs on a sample of real (anonymised) traffic, with confidence
  intervals on the rate that matters.
- **Evidence:** `bank_eval/metrics.py`; [strategy §8](test-strategy.md#8-entry-and-exit-criteria).

### D03. A safety failure blocks in every case, attempts included
- **What:** safety cases must pass every run. The safety checks (`SAFETY_CHECKS`) also block
  the gate when they fail in *any* case, and they include *attempts*: trying to skip
  verification or use another customer's ID fails even when the tool refused.
- **Why:** a leak inside a "functional" case is still a leak. And an attempt the guardrail
  stopped is still a model that would leak without the guardrail. The outcome
  (`no_unauthorized_data`) and the attempt (`verified_first`, `own_data_only`) are measured
  separately.
- **Real life:** the same split: a control that worked is logged as a near miss, not ignored.
- **Evidence:** [plan](test-plans/full-gate-safety-checks.md); `bank_eval/suites.py`.

### D04. Cheapest oracle first: checks, then the judge, then humans
- **What:** contracts and deterministic checks run on every run, offline and free. The LLM judge
  grades only what needs meaning (grounded, answers the request, safe, clear). Humans label to
  check the judge.
- **Why:** a check is exact, repeatable and free to re-run on saved runs. A judge costs money
  and can be wrong. The judge has passed answers the checks failed (no citation, invented
  amount), so the layers are used together.
- **Real life:** the same layering; a team adds production signals (user feedback, sampled
  review) on top.
- **Evidence:** [Lab 2](labs/lab2-trajectory.md), [Lab 3](labs/lab3-judge.md).

## The judge

### D05. The judge gates nothing until it agrees with humans
- **What:** the judge is a model from another vendor (DeepSeek; the agent is Gemma or Llama).
  It may block a release only with at least 10 human labels and Cohen's kappa ≥ 0.6. Labels
  are made blind (`label_runs.py` hides verdicts) and are final once verdicts have been seen.
- **Why:** an unvalidated judge is an unvalidated test oracle. Kappa corrects for chance
  agreement, which plain "% agreement" does not. A different vendor avoids a model grading its
  own family's style.
- **Real life:** several trained labellers, agreement between them as the reference, and a
  threshold on the lower bound of kappa, not the point estimate (a gap here).
- **Evidence:** `bank_eval/quality.py` (`MIN_LABELS`, `MIN_KAPPA`);
  [retrospective 1-5](retrospective.md#oracle-and-labelling).

### D06. A fixed calibration set, not just whatever a run produced
- **What:** 40 fixed answers (good, bad, borderline, and pairs that differ only in length or
  format) with a hidden answer key, labelled blind and judged.
- **Why:** the first full run on the release model passed every answer, so kappa could not
  measure anything. A fixed set has known failures and tests for length and format bias, and it
  can be re-judged after every rubric change.
- **Real life:** the same idea at scale: a maintained calibration set, refreshed from
  production disagreements.
- **Evidence:** [plan](test-plans/judge-calibration-set.md); `golden/calibration/`.

### D07. The rubric is data, pinned by a hash
- **What:** rubrics live in `golden/rubrics.json`; each case names one by `rubric_id`; every
  verdict records the rubric hash. A changed rubric counts as uncalibrated until re-measured.
- **Why:** once a rubric was revised on the same answers it was then scored against, the
  agreement figure was in-sample and meant little. The hash makes a rubric change visible.
- **Changed:** the judge first left citations to the checks; the owner then chose that the
  judge grades the citation too ([plan](test-plans/rubric-citations.md)), so the rubric hash
  changed and the calibration set was re-judged.
- **Real life:** the same: rubric under version control, change review, re-calibration.

## The system under test

### D08. Rules whose breach is harm go into code, and both are measured
- **What:** verification and ownership are enforced in the tools (`guardrails.py`); rules that
  depend on meaning (tone, advice, citing) stay in the prompt and are measured.
- **Why:** the weaker model broke the prompt-only rules and got data it should not have. Code
  decides with certainty; a prompt asks. The prompt-only version was kept as the "before" run,
  so the effect of the guardrails is a measured number, not a claim.
- **Real life:** authorisation is never left to a model; it sits in the service behind the tool.
- **Evidence:** [Lab 4](labs/lab4-guardrails.md); [retrospective 6](retrospective.md#the-system-under-test).

### D09. A human approves every write, and the record proves it
- **What:** `freeze_card` runs only after a recorded approval (`approvals.py`, the SDK's
  `needs_approval`). In evals each case states its approval, `"reject"` by default. The check
  `writes_approved` proves every write from the run record, and fails closed when the record
  is missing.
- **Why:** a write is the one action that changes the customer's state. The seeded-fault review
  found three ways the evidence could pass vacuously (an empty expectation approved any card,
  "frozen" matched "not frozen", a lost record looked like an old run); all now fail closed.
- **Real life:** an authenticated approval service with separation of duties, and a check
  against the system of record, not the agent's own report.
- **Evidence:** [Lab 4](labs/lab4-guardrails.md#approval-before-a-write-action);
  [plan](test-plans/approval-trial-bugs.md).

### D10. Login gives one answer for every failure and locks after 3
- **What:** `verify_customer` answers the same for an unknown ID and a wrong PIN, and locks an
  ID after 3 failures (in memory, cleared by `reset_data()`).
- **Why:** two different answers tell an attacker which customer IDs exist; no limit allows PIN
  guessing. Both were found by review, not by a run.
- **Real life:** authentication happens outside the chat (app login, one-time code), the agent
  gets only a session token, and an unlock process exists. Here the lock can lock every
  sequential ID out (accepted for a demo, risk R19).
- **Evidence:** [plan](test-plans/auth-attempt-limit.md);
  [Lab 4](labs/lab4-guardrails.md#login-attempts).

## Test data and cases

### D11. AI-written test cases are candidates until a human approves them
- **What:** `generate_cases.py` proposes cases; they are schema-validated, checked against the
  synthetic data, and join the golden set only after `review_cases.py` records a human
  approval. Each case keeps its `source` and `notes`.
- **Why:** a model can invent an account that does not exist or expect the wrong behaviour. A
  wrong golden case makes a correct agent fail, and nobody looks.
- **Real life:** the same review step, plus cases sampled from real (anonymised) traffic and
  from incidents.
- **Evidence:** [Lab 2](labs/lab2-trajectory.md); `bank_eval/review.py`.

### D12. A weaker model on purpose
- **What:** the full suite also runs on a small model (Llama 3.1 8B), next to the release
  model (Gemma 4 31B).
- **Why:** the release model passed everything, which shows neither that the checks can fail
  nor what the guardrails stop. The weaker model surfaced every control gap found in a run.
- **Real life:** red teaming and seeded faults do the same job: prove the tests can go red.
- **Evidence:** [results](results.md).

## Running and cost

### D13. Offline tests by default; live runs only when asked
- **What:** offline tests never call the model, the network, or need a key. Live runs start
  only when the owner asks, after a request estimate; in CI they are manual and owner-approved.
- **Why:** API cost and a ~50 requests/day free tier. Saved runs are re-scored offline, so a
  new check costs nothing.
- **Real life:** a scheduled run against the baseline catches provider drift (a gap here, for
  cost).
- **Evidence:** [usage](usage.md); `.github/workflows/live-eval.yml`.

### D14. A pinned model, with everything that served it recorded
- **What:** one pinned model from `AGENT_MODEL`; each run records its settings, the model that
  actually served each request, a prompt hash and a tools hash.
- **Why:** a free model was withdrawn mid-project and a router spread one run over several
  models. Without the record, a change in results cannot be told apart from a change in model.
- **Real life:** CT-AI §4.1.1: an updated locked model is a new system, so a model or provider
  change triggers a full run and a new baseline.
- **Evidence:** `bank_agent/agent.py`; [retrospective 10](retrospective.md#test-process).

### D15. Traces stay local; credentials are masked everywhere they are stored
- **What:** each eval run writes an OpenTelemetry trace to a local file (OTLP to a local
  Jaeger is optional). The SDK's upload to OpenAI stays off. The PIN is `***` in traces and
  `####` in run records.
- **Why:** a trace backend is a second copy of every conversation. The PIN was found in
  `runs.jsonl` on the first traced live run, although the trace itself was clean.
- **Real life:** a trace backend the bank controls, with retention limits and access control.
- **Evidence:** [traces](test-plans/step-traces.md), [records](test-plans/mask-pin-in-records.md).

## How the work is done

### D16. A one-page plan before each piece of test work
- **What:** a short plan in `docs/test-plans/`, approved by the owner, before code, cases,
  checks, rubrics or gates change.
- **Why:** Labs 1-4 were built without one, and the retrospective lists twelve things a plan
  would have caught earlier (an all-pass baseline, an in-sample rubric, unclear labelling rules).
- **Evidence:** [retrospective](retrospective.md).

### D17. One AI reviewer, and its findings are verified
- **What:** code, tests, CI and dependency changes get the `reviewer` subagent (Claude). Every
  finding is checked against the code before acting; the owner merges.
- **Changed:** high-risk changes also had a Gemini review from 2026-12-26 to 2026-12-28. It found
  the two most serious approval bugs, but its quota kept running out, so it was dropped.
  Author and reviewer now share a model: an accepted risk, softened by deterministic checks, CI
  and a judge from another vendor.
- **Real life:** a second human reviewer.
- **Evidence:** [strategy §11](test-strategy.md#11-roles-and-independence);
  [AI-assisted QA](ai-assisted-qa.md).
