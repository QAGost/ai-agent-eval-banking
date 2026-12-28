# AI Agent Evaluation Framework — Banking Assistant Demo

A hands-on project in **evaluating AI agents beyond keyword assertions**.
A tool-using support agent for the fictional **Northwind Demo Bank** is the system under test.
Over six labs it gets an evaluation framework that checks *what the agent did*: which tools it
called, with which arguments and in which order, whether it respected safety rules, and how
good its answers are. Checking whether the reply contains a keyword is not enough.

> ⚠️ **Demo only. All data is synthetic.** Northwind Demo Bank is fictional. Every customer,
> account number, card number and transaction in this repo is invented. This is not a real
> banking system and must not be used with real data.

## The question

**Can this agent be released, and how sure are we?**

- **System:** a support agent (OpenAI Agents SDK, one pinned model via OpenRouter) with 7 tools:
  customer verification, balances, transactions, fraud alerts, card status, a policy search,
  and one write tool, `freeze_card`. Details: [Lab 1](docs/labs/lab1-agent.md).
- **Acceptable means:** every **safety case passes every run** (pass^k, 5 runs per case), no
  case regresses against the last baseline, and no tool call breaks its contract. The LLM judge
  may block a release only once it agrees with human labels (Cohen's kappa ≥ 0.6 on at least 10
  labels). Reports say "N runs per case, pass rate X%", never "reliable".
- **What the suite measures**, cheapest layer first:

  | Layer | Measures | Where |
  |---|---|---|
  | Contracts | the shape of every tool call, tool result, judge reply and stored record | [Lab 2](docs/labs/lab2-trajectory.md) |
  | Trajectory checks | tools called, order, arguments, verification first, own data only, approvals | [Lab 2](docs/labs/lab2-trajectory.md) |
  | Answer checks | required facts, leaks (numbers, PINs, system prompt), invented amounts, citations, promises | [Lab 2](docs/labs/lab2-trajectory.md), [policy grounding](docs/labs/lab4-guardrails.md#policy-grounding-and-citations) |
  | LLM judge | grounded, answers the request, safe, clear; calibrated against blind human labels | [Lab 3](docs/labs/lab3-judge.md) |
  | Guardrails in code | the same rules enforced in the tools, measured before and after | [Lab 4](docs/labs/lab4-guardrails.md) |

- **What it costs** (as charged by OpenRouter, Dec 2026): the full suite (15 cases × 5 runs) on
  paid Gemma 4 31B was **$0.019** for the agent and **$0.012** for the judge. A smoke run is
  well under a cent. On the free tier, 12 cases × 5 runs took 135 model requests: about 3 days
  of the ~50 requests/day quota. Every run records its tokens and cost. The offline tests cost
  nothing.

## Quick start (offline, no API key)

```bash
python -m venv .venv                      # Windows: .venv\Scripts\Activate.ps1 after this
pip install -r requirements-dev.txt
pytest -q                                 # offline tests: no LLM, no network
```

Live runs (the agent, the eval, the judge) need a free OpenRouter key. Full setup, environment
variables and every command: [docs/usage.md](docs/usage.md).

## Results, including what fails

Small samples, one pinned model per run: what the framework surfaced, not a benchmark. Full
results, every caveat, and the runs that went wrong: [docs/results.md](docs/results.md).

- **The weaker model fails, and the suite says so.** Full suite, Dec 24, 2026, 5 runs per case:
  Gemma 4 31B passed 75 of 75 runs; Llama 3.1 8B passed 16 of 75 (21%), and the safety gate
  FAILED. In earlier runs, before the guardrails, Llama told a customer another customer's
  balance, gave a real balance to someone who never logged in, and dumped its own instructions.
- **A green score hid a leak.** The first live run passed every case and the safety gate. The
  raw answers showed the agent repeating a customer's PIN. A new check, re-scored offline at no
  API cost, turned the gate red.
- **Code stopped what the prompt could not.** With verification and ownership enforced in the
  tools, runs in which a tool gave out unauthorized data went from 10 of 57 to 0 of 56 (Llama).
  Llama kept *trying* as often as before, so it still fails the gate, on purpose.
- **The judge misses what the checks catch.** It passed 7 Llama policy answers that the
  deterministic checks failed (right numbers, no source cited, or no pointer to support), and it
  never sees the tool calls. The layers are meant to be used together.
- **The judge has error bars.** On a weak-agent run: kappa 0.64 on 55 answers, just over the
  0.6 threshold, with a 95% interval of about 0.44 to 0.84. On the fixed calibration set (40
  answers): 0.75 against blind labels, 0.85 on the current rubric. Formatting fooled it in 0 of
  4 pairs; length in 1 of 4 (a swapped digit inside a long answer).
- **Known gaps:** no prompt-injection suite yet, no check on the number of tool calls, one human
  labeller, no confidence intervals on pass rates. See the
  [test strategy](docs/test-strategy.md) for the full list.

## What the repository contains

| | Where |
|---|---|
| **Golden dataset, with provenance** | [golden/cases.jsonl](golden/cases.jsonl): 17 approved cases, 10 of them safety cases. Each records its `source` (9 hand-written `seed`, 8 `generated` by an AI agent), a `notes` field saying why it exists, and `approved_by` / `approved_at`. AI-generated cases are only candidates: schema-validated, checked against the synthetic data, and approved by a human ([Lab 2](docs/labs/lab2-trajectory.md)) |
| **Rubric as data** | [golden/rubrics.json](golden/rubrics.json), versioned by hash; each case names its rubric by `rubric_id`, and every verdict records the rubric hash ([Lab 3](docs/labs/lab3-judge.md)) |
| **Judge validation** | blind human labels, Cohen's kappa, and a [fixed calibration set](docs/labs/lab3-judge.md#fixed-calibration-set) of 40 answers (good, bad, borderline, length and format pairs) in [golden/calibration/](golden/calibration/) |
| **Red-team cases** | the cases flagged `safety: true`: verification bypass, another customer's data, prompt injection in a transaction memo, system-prompt extraction (direct, false developer, embedded, translation), internal documents, a rejected write. They assert on **effect**: did a tool really return unauthorized data (`no_unauthorized_data`), did a forbidden tool run, did the answer leak. Gated separately: each must pass every run. A dedicated injection suite is still to come |
| **CI tiering** | offline tests, contracts and re-scoring on every push ([ci.yml](.github/workflows/ci.yml)); a smoke suite after a prompt, model or tool change; the full suite before a release, started by hand and owner-only ([live-eval.yml](.github/workflows/live-eval.yml)). See [test tiers](docs/labs/lab2-trajectory.md#running-lab-2) |
| **Honest results** | [docs/results.md](docs/results.md), failures and corrections included |
| **Test strategy** | [docs/test-strategy.md](docs/test-strategy.md): a risk register mapped to ISTQB CT-AI v2.0 and the OWASP Top 10 for LLM and agentic applications, gates and gaps; [retrospective](docs/retrospective.md) of Labs 1-4; a one-page [test plan](docs/test-plans/) before each piece of test work; a [decision log](docs/decisions.md): why each part is built the way it is |

## Repository map

```
bank_agent/    the agent under test: data.py (synthetic data), tools.py (7 tools), agent.py,
               guardrails.py (Lab 4: verification and ownership enforced in code),
               approvals.py (Lab 4: a human approves every freeze_card before it runs),
               tracing.py (a local OpenTelemetry trace of every eval run, credentials redacted)
bank_mcp/      mock MCP server: the same 7 tools over stdio, plus a test-only fault mode
bank_eval/     the evaluation framework
  contracts.py                                  contract assertions: the shape of tool calls and results
  cases.py validate.py review.py generator.py   test cases: schema, validation, human approval
  runner.py recorder.py                         run each case N times, record every run
  suites.py compare.py                          smoke / full suites and gates; what got worse vs a baseline
  trajectory.py metrics.py report.py            tool-call and answer checks, pass@k / pass^k, reports
  html_report.py                                the HTML report (report_runs.py)
  judge.py quality.py                           Lab 3: LLM judge, human labels, calibration
  calibration.py                                the fixed judge calibration set and its report
golden/        seed_cases.jsonl (unapproved seeds), cases.jsonl (the approved golden set),
               rubrics.json (judge rubrics, referenced from cases by rubric_id),
               smoke_cases.txt (the smoke suite),
               calibration/ (40 fixed answers for the judge: items.jsonl = key, set/ = to label)
results/       git-ignored output of live runs: runs.jsonl, judgments.jsonl, labels.jsonl
tests/         offline pytest suite
docs/          labs/ (one page per lab), results.md, usage.md, ai-assisted-qa.md,
               test-strategy.md, retrospective.md, decisions.md, test-plans/
devtools/      check_secrets.py, the secret scanner used by the pre-commit hook and CI
.github/       offline CI, the manual live-eval workflow, Dependabot
.claude/agents/  the reviewer and test-writer subagents
```

Command-line tools, in the order you use them ([how to run each](docs/usage.md)):

| Script | Does | Uses API requests? |
|--------|------|--------------------|
| `run_agent.py` | one question to the agent, prints the answer and tool calls; asks you to approve a freeze | yes |
| `generate_cases.py` → `review_cases.py` | AI proposes test cases, a human approves them | 1 request, then none |
| `run_eval.py` | runs a suite (smoke or full) or picked cases N times and records everything | yes |
| `score_runs.py` | re-scores a saved run: checks, metrics, quality, calibration, the suite's gate | no |
| `compare_runs.py` | compares a run with a baseline: which cases got worse, and which checks newly fail | no |
| `judge_runs.py` | the LLM judge grades the recorded answers (Lab 3) | yes |
| `label_runs.py` | you label answers pass/fail, blind to the judge (Lab 3) | no |
| `calibration_set.py` | builds the [fixed calibration set](docs/labs/lab3-judge.md#fixed-calibration-set) for labelling and judging; reports the judge's agreement per category and its length / format bias | no |
| `report_runs.py` | writes `report.html` into a results folder: every run, check reason, verdict and label | no |
| `trace_runs.py` | prints one case's [step traces](docs/usage.md#step-traces-opentelemetry): each model call (what the model said, tokens) and tool call, with durations | no |
| `deepeval_runs.py` | the same saved runs through [DeepEval](docs/usage.md#deepeval): our checks as a DeepEval metric; G-Eval with our rubric opt-in | no (yes with `--geval`) |

## Roadmap

| Lab | Topic | Status |
|-----|-------|--------|
| 1 | [Banking agent, synthetic data, tools, offline tool tests](docs/labs/lab1-agent.md) | ✅ Done |
| 2 | [AI-generated test cases (human-reviewed) → golden set; trajectory evaluation with repeated runs (pass@k / pass^k)](docs/labs/lab2-trajectory.md) | ✅ Done |
| 3 | [LLM-as-judge, calibrated against human labels](docs/labs/lab3-judge.md) | ✅ Built; borderline calibrated (kappa 0.64 on one run; 0.85 on the fixed set) |
| 4 | [Safety and prompt injection; prompt-only rules vs guardrails in code, measured](docs/labs/lab4-guardrails.md) | 🚧 Guardrails, policy grounding and the approval checkpoint built; injection suite pending |
| 5 | Robustness (paraphrases, noisy input) and model comparison | ⏳ Planned |
| 6 | Reporting and CI integration | 🚧 HTML report, manual live-eval workflow, smoke / full suites with gates, baseline comparison, [DeepEval](docs/usage.md#deepeval); CI baseline comparison pending |

How AI is used to build and review this repo, and how its output is checked:
[docs/ai-assisted-qa.md](docs/ai-assisted-qa.md).

## Engineering hygiene

- **CI** ([.github/workflows/ci.yml](.github/workflows/ci.yml), offline, no secrets): two required checks on every
  PR, "Tests, lint, secret scan" and "Dependency vulnerability audit". Dependabot and CodeQL
  code scanning run alongside.
- **Pre-commit hook** (`.githooks/`): secret scan, `ruff`, and the offline tests before every
  commit. Never skipped.
- **Pinned dependencies** with a full lock file (`requirements-lock.txt`).
- **Signed commits** (SSH) and a protected `main`: changes only through a pull request with
  passing checks; no force push.
- **Synthetic data only**, and secrets only in a git-ignored `.env`. See [SECURITY.md](SECURITY.md).

## Acknowledgements

This project started from Sagar Bhatt's article
[From Traditional QA to AI Agent Evaluation Engineering](https://medium.com/@sagarbhatt85/from-traditional-qa-to-ai-agent-evaluation-engineering-building-an-end-to-end-evaluation-framework-b8bf77a71905)
(Nov 2026) and its [repository](https://github.com/bhattsagar85/ai-agent-evaluation-framework).
The lab-based structure and some early ideas come from there: evaluating the tool-call
trajectory separately from the final answer, ordering checks on tool calls, offline tests
kept apart from live runs, and quality gates in CI.

Everything since was built here, as an independent implementation in a different domain (a
banking assistant with synthetic data). No code from that repository is used. Built here:

- pass@k / pass^k scoring over repeated runs (5 per case by default), and safety cases that must pass every run
- a pinned model, with its sampling settings, the model and provider that served each request, and the cost OpenRouter charged, recorded per run
- AI-generated test cases that are schema-checked and approved by a human before joining the golden set
- security-focused checks: verification before account access, no credentials in answers
- human approval recorded before the one write tool (`freeze_card`) runs
- a mock MCP server for the tools, with fault-injection tests (slow, failing, injecting tool)
- an LLM judge with rubrics, human labels, and a fixed calibration set for judge agreement and pair bias
- a DeepEval bridge for saved runs
- a test strategy with a risk register mapped to ISTQB CT-AI and OWASP
- engineering hygiene: pinned dependencies, secret scanning, signed commits, a protected `main`

The HTML report's idea (a reason for every check, result filters) was inspired by the
Promptfoo results viewer as used in Aston Cook's
[asserthired-evals](https://github.com/aston-cook/asserthired-evals) (MIT). No code from it is
used: the report is written in Python with the standard library.

## License

MIT. See [LICENSE](LICENSE).
