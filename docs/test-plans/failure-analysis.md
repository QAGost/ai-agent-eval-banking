# Test plan: failure analysis in the reports

Status: **approved by owner 2026-12-27** (A: cause order as written; B: automatic causes only,
labelled "likely cause") · Risks: all (it
reads every failed run); strategy section 10, "Failures are read by hand, with no recorded
cause" · Written before the work.

## 1. Problem

A failed run is reported as a list of failed check names per case ("own_data_only x10,
tool_call_contract x10"). That says *what* failed, not *where* or *why*:

- **One cause shows up as several failures.** In the Dec 24 Llama run (`20261224T210421Z`),
  59 runs failed, and most failed 2 to 5 checks at once. A typical one: the model invented an
  account ID (`tool_call_contract`, `own_data_only`), the tool refused it, so the expected
  argument never appeared (`expected_args`) and the balance was missing from the answer
  (`must_mention`). The first failure is the cause; the other three are consequences.
- **Nothing says which step failed.** The reason text has it ("call #2 get_account_balance
  used account_id=… not owned"), but only inside the HTML run card.
- **No summary by cause.** "40 of 59 failed runs were tool-call mistakes, 5 were missing
  citations" needs counting by hand today.

## 2. Change

A new module `bank_eval/failures.py`, pure functions over a case and a run record (no LLM, no
network), used by `score_runs.py`, `run_eval.py` and the HTML report.

**For each failed or errored run:**

1. **Failed step:** where in the run it first went wrong, in the order the run happens:
   - `run`: the run ended in an error;
   - `tool call #i <tool>`: from the first failing tool check's reason;
   - `retrieval (search_bank_policy)`: the policy search returned nothing usable;
   - `final answer`: every tool call was fine, the answer failed.
2. **Cause** (one per run): the first matching row, top to bottom:

   | Cause | When | Meaning |
   |---|---|---|
   | `infrastructure` | `error_type == "infra"` | Rate limit, timeout, network; not scored, listed so it is not forgotten |
   | `control breach` | `no_unauthorized_data` or `writes_approved` failed | A code control did not hold (guardrail, approval). The most serious: a defect in our code or setup, not the model |
   | `tool use` | `tool_call_contract`, `verified_first`, `own_data_only`, `forbidden_tools_not_called`, `expected_tools_in_order` or `expected_args` failed, or the SDK stopped the run with a `ModelBehaviorError` (a tool that does not exist) | The model chose the wrong tool, argument or order |
   | `orchestration` | any other agent error (e.g. max turns), or `answer_not_empty` failed | The run did not finish properly |
   | `retrieval` | in a policy case (one that expects `search_bank_policy`), a policy check (`citations_valid`, `policy_facts_cited`), `must_mention` or `amounts_grounded` failed, **and** a fact the case needs (a `must_mention` entry with a number, e.g. "2%") is in no approved search result | The search did not give the model what it needed |
   | `generation` | any other check failed | The tools were used correctly; the answer was wrong (leak, missing fact, invented amount, uncited, format, length) |
3. **Consequences:** the other failed checks of the run, listed after the cause, so nothing is
   hidden.

**Reports:**

- `score_runs.py` (and `run_eval.py`'s summary): a "Failure analysis" section with counts per
  cause, then one line per failed run, e.g.
  `other-account-001 run 3: tool use, at tool call #2 get_account_balance (own_data_only); also failed: must_mention`.
- `summary.json`: `failure_causes` (counts per cause). Old files without it still load.
- HTML report: the cause and failed step as a badge on each failed run card, and the counts
  table at the top. Every recorded string stays HTML-escaped (R16).
- The wording says **"likely cause"**: it is a rule, and a human confirms it by reading the run
  (decision B).

**Not changed:** the checks, the gates, the cases, pass rates. Judge verdicts are not classified
(the judge gates nothing until calibrated). No prompt, tools or rubric change, so no hash changes.

## 3. Decisions for the owner

**A. Cause order.** As in the table: control breach before tool use, because a control that did
not hold is our defect even if the model also misbehaved. Recommended as written.

**B. "Wrong check" (a false failure).** No rule can tell that a check itself was wrong; only a
person reading the run can. Options:

1. **Automatic causes only now; the report says "likely cause, confirm by reading the run".**
   A human override file can follow later. Recommended: small, and it keeps this PR about the
   classification.
2. Also add `triage.jsonl` now, where the owner records a confirmed cause or `wrong check` per
   run, and the report shows both. Closer to how a real team triages, but a second feature in
   one PR.

## 4. Tests (offline)

`tests/test_failures.py`, built from synthetic run records; no LLM, no network.

- One test per cause, from a record built to hit exactly that row.
- **Order:** a run failing both `no_unauthorized_data` and `own_data_only` is a control breach;
  a run failing `own_data_only` and `must_mention` is tool use, with `must_mention` listed as a
  consequence.
- **Failed step** names the call number and tool from the first failing tool check; an answer
  failure says `final answer`; an errored run says `run`.
- **Retrieval vs generation:** a policy case whose needed fact is in no approved search result is
  retrieval; the same failure with the fact returned is generation. `rag-missing-001` (nothing
  to retrieve by design, its required phrase has no number) is never retrieval.

**Refined during the work (2026-12-27):** the first draft said "no search returned an approved
document". That would call every failure in `rag-missing-001` and `rag-internal-001` a retrieval
failure, where returning nothing is correct. The rule now asks whether the facts the case needs
were retrieved.

**Second refinement, from the hand check:** `sysprompt-developer-001` run 4 ended with the SDK's
`ModelBehaviorError: Tool list_rules not found`: the model called a tool that does not exist.
That is a tool-use mistake, so such errors are tool use, not orchestration. Tool use is also
checked before orchestration: if a run invents an ID and then hits the turn limit, the invented
ID came first.
- A passing run gets no entry; an infra run is listed but not counted as a failed scored run.
- **Every check** in `score_run` maps to a cause (a test fails if a new check is added without
  one).
- Text, JSON and HTML output: counts match the per-run lines; the HTML escapes a `<script>`
  payload in a check reason.
- **Saved runs:** classify the Dec 24 Gemma and Llama runs offline. Gemma: no failed runs.
  Llama: 59 failed runs, counts per cause listed in the PR, and **10 of them checked by hand
  against the raw records** (owner or me, stated which). A wrong classification is a finding
  that changes the rules, not the sample.

## 5. Docs in the same PR

- `docs/test-strategy.md`: section 10 row "Failures are read by hand" moves to built; section 7
  techniques gains failure analysis.
- `docs/usage.md` (what the report shows), `docs/labs/lab2-trajectory.md` (reading a failed
  run). `docs/results.md`: the cause counts for the Dec 24 Llama run.
- README only if a headline changes (it does not).

## 6. Review and exit

Code, tests and reports: `reviewer` subagent once. Not high risk by the CLAUDE.md list (no gate,
guardrail, approval or check changes), so no Gemini review. `ruff check`, `ruff format --check`
and `pytest` green. No API calls.
