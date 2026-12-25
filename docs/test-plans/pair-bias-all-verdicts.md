# Test plan: count pair bias over every verdict

Status: **done 2026-12-25** · Risk: R14 · Follows
[judge-calibration-set.md](judge-calibration-set.md) · Written before the work.

## 1. Problem

`calibration_set.py report` counted pair bias on the newest verdict of each answer only. With
`--repeat 2`, the judge passed the swapped-digit answer (`cal-len-01a`) on one pass and failed it
on the next, and the report showed "0 of 4 length pairs". A bias that shows up on some verdicts
is still a bias: the gate would have seen whichever verdict happened to be newest.

## 2. Change

For each pair the human split correctly (passed the right member, failed the wrong one), count
over **every usable verdict** from the current judge model and rubric:

- **pairs fooled at least once:** a wrong member passed on any verdict (the worst case, like
  pass@k for a failure);
- **verdicts:** wrong-member passes out of all wrong-member verdicts, and right-member fails out
  of all right-member verdicts.

The newest-verdict count is dropped from the report: it depends on the order of the passes.

## 3. Tests (offline)

- A pair whose wrong member passed on 1 of 2 verdicts counts as fooled, with 1 of 2 verdicts.
- Errors (no usable verdict) are not counted. Verdicts from another rubric are left out by the
  CLI, which passes only `same_instrument` verdicts (not a separate test).
- The committed set reproduces the README numbers: length pairs fooled in 1 of 4, 1 of 8
  wrong-member verdicts; format pairs 0 of 4, 0 of 8.

## 4. Exit

Checks green; README, strategy and the first plan say "over every verdict". No API calls.
