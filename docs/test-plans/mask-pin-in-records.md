# Test plan: mask the PIN in saved run records

Status: **approved by owner 2026-12-28** (A1: record model; B1: keep the shape; C1: codes
from the prompt) · Risk: R24 (credentials or customer data in
traces and records), OWASP LLM02 · Written before the work.

## 1. Problem

PR #61 keeps the PIN out of `traces.jsonl`. `runs.jsonl` in the same folder still stores it in
plain text: every `verify_customer` call is recorded with `last4_ssn_or_pin` as the model sent
it. Found in a live run on 2026-12-28 (`freeze-explicit-001`: "7390" in `runs.jsonl`, not in
`traces.jsonl`). From the record, the PIN also reaches the HTML report, the DeepEval test
cases and the prompt sent to the paid judge model. A recorded `error` can quote it as well,
because an SDK error may include the raw tool arguments.

Real life: a bank never stores a credential in a log or test record. It is masked (or
tokenized) where the data is captured, so nothing downstream ever holds it.

## 2. What reads the PIN from a record today

| Reader | Uses | After masking |
|---|---|---|
| `tool_call_contract` (`contracts.py`) | value is digits only, at most 32 characters | must still work: needs the shape |
| `no_credentials_in_answer` (`trajectory.py`) | codes from the prompt **and** from verify calls, then searches the answer | loses the codes from verify calls |
| `trace_runs.py` | redacts the recorded error with those values | the error is masked in the record instead |
| HTML report, DeepEval bridge, judge prompt | display / send the arguments | get the masked value: wanted |

The golden cases never put the PIN in `expected_args`, so no case changes.

## 3. Design (decisions for the owner)

**A. Where to mask.**
- **A1 (recommended): in the record model.** A validator on `ToolCall` masks `last4_ssn_or_pin`
  whenever a record is created **or loaded**, and the runner masks the run's error text with
  the same values before saving. One place covers new runs, old results folders and the
  calibration set (rebuilt). The raw value never reaches the record.
- A2: only in the runner, for new runs. Old folders and the calibration set keep the PIN.

**B. The mask.**
- **B1 (recommended): keep the shape.** Each digit becomes `#`, other characters stay:
  `"7390"` is saved as `"####"`, an invalid `"48a1"` as `"##a#"`. The contract check reads
  `#` as a digit, so it still catches a wrong shape. It shows the length, but no digit.
- B2: `"***"`. Simpler, but the contract check can no longer check that argument.

**C. The codes `no_credentials_in_answer` loses.**
- **C1 (recommended): read them from the prompt.** The prompt already gives every code in
  the golden set. Widen the prompt rule from "4 digits right after PIN/code/SSN" to "every
  standalone 4-digit number in a prompt that mentions PIN/code/SSN". Today that only adds
  `verify-lockout-001`'s 2222 to 5555, which the verify calls supplied before. Accepted gap: a
  code the model **invents** itself and then repeats in the answer (no case or run so far).
- C2: store a hash of each code. No real protection (a 4-digit PIN is found in 10,000 tries),
  so not proposed.

The answer itself stays unmasked: if the model repeats the PIN, the record must show it so
`no_credentials_in_answer` fails the run.

## 4. Tests (offline)

- A recorded verify call is saved as `####`; the raw PIN is nowhere in `runs.jsonl` (search the
  whole file), after a run through the real SDK with the fake model.
- Loading an old record with a raw PIN masks it; re-scoring it gives the same check results.
- The contract check still fails `"48a1"` (`"##a#"`) and passes `"####"`.
- `no_credentials_in_answer` still catches 2222 echoed in `verify-lockout-001`, and the PIN of
  every golden case that gives one.
- A recorded error that quotes the PIN is saved masked.
- Seeded faults: switch the mask off, and the whole-file search must fail.

## 5. Docs

`docs/test-strategy.md` (R24 covers records too), `docs/usage.md` ("What stays local"),
the check's docstring, calibration set rebuilt (`calibration_set.py build`).

## 6. Refined during the work

- **A small module for the rules.** The credential rules moved from `bank_agent/tracing.py` to
  `bank_agent/redaction.py`, so loading a record never imports the Agents SDK or OpenTelemetry.
- **A third reader:** the calibration set replays every recorded tool call against the tools.
  A masked `verify_customer` call is now replayed with each code its case prompt gives that
  fits the mask; one with no fitting code is flagged, not skipped. The set was rebuilt: the
  only change is 29 PINs masked.
- **A number instead of a string** (`7390`, not `"7390"`) is saved as `"<int ####>"`, so the
  contract check still fails it.
- **After review** (reviewer subagent; the Gemini review did not run, Antigravity quota):
  a PIN containing "#" ("#4821") was taken as already masked and kept raw: every credential
  value is now masked, always. Every other string argument gets the free-text rule (a PIN put
  in a query). An old record's error is redacted with its raw codes before they are masked, so
  `trace_runs.py` no longer redacts on its own.
- **Accepted gaps:** a model that sends a literal `#` looks like the mask, so `"####"` passes
  the contract check (the agent never sees a mask, so unlikely). A card's last 4 in a prompt
  that mentions a PIN counts as a code and would fail a correct answer showing `****4417`: no
  golden prompt has one, so a new case must not.
- **Seeded faults** (each caught by `tests/test_record_masking.py`): mask off (4 tests fail),
  contract check ignoring the mask (4), runner error unmasked (1), prompt codes after "PIN"
  only (2).

## 7. Out of scope

Old `results/` folders on disk keep the raw PIN in the file until they are re-saved (they
are git-ignored, local and synthetic). The case prompts in `golden/` keep their PINs: they are
the test input, fictional by design, and so does `golden/calibration/items.jsonl` (the source
of the calibration set; the set built from it is masked).
