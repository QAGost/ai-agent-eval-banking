# Setup and usage

[README](../README.md) · [Results](results.md)

## Setup

Requires **Python 3.13** and a free [OpenRouter](https://openrouter.ai) API key. The key is
only needed for live agent runs, not for the tests.

**Windows (PowerShell)**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
copy .env.example .env      # then edit .env and add your key
```

**macOS / Linux**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # then edit .env and add your key
```

`.env` is git-ignored. Never commit your key.

**Enable the pre-commit checks** (once per clone, any OS):
```bash
git config core.hooksPath .githooks
```
Every commit then runs, offline: a secret scan of the staged files
([devtools/check_secrets.py](../devtools/check_secrets.py)), `ruff check`, `ruff format --check`
and the offline tests. A failing check blocks the commit.

Dependencies are pinned in `requirements.txt` / `requirements-dev.txt`;
[requirements-lock.txt](../requirements-lock.txt) records the full tested environment
(`pip install -r requirements-lock.txt` for an exact reproduction).

| Variable | Purpose | Default |
|----------|---------|---------|
| `OPENROUTER_API_KEY` | OpenRouter API key | (required for live runs) |
| `AGENT_MODEL` | Model ID on OpenRouter (one pinned model) | `google/gemma-4-31b-it:free` |
| `AGENT_TEMPERATURE` / `AGENT_TOP_P` / `AGENT_MAX_TOKENS` | Sampling settings | `0.3` / `1.0` / `1024` |
| `AGENT_SEED` | Optional sampling seed | (not sent) |
| `AGENT_PROVIDER` | Optional: pin one OpenRouter provider, no fallbacks | (OpenRouter picks) |
| `RUNS_PER_CASE` | Runs per test case in `run_eval.py` | `5` |
| `JUDGE_MODEL` / `JUDGE_TEMPERATURE` / ... | Lab 3 judge model and settings (`JUDGE_` prefix, same settings as `AGENT_`) | `deepseek/deepseek-v4.1-flash-1017` / `0` |

## Run the offline tests

```bash
pytest -v
```

These tests never call an LLM and need no API key.

## Lint and format

```bash
ruff check .
ruff format --check .
```

## Run the agent

```bash
python run_agent.py 'I am customer CUST-1002, PIN 7390. Is the $1,240 charge on my account suspicious?'
```

If the agent wants to freeze a card, it stops and asks you `Approve freeze_card({...})? [y/N]`;
only `y` lets it run. The output shows the agent's final answer, followed by the list of tool calls it made (tool
name and arguments), every approval decision, the run latency, the number of model requests used, which model served
them, and the tokens and cost. Evals use one pinned model (not the `openrouter/free` router, which picks a different
model per request), so runs are comparable. Every eval run records the model settings (in
`meta.json` and each run record) and the model and provider that actually served each request;
the report lists the served models and providers. Each run and each judge call also records its
tokens and **the cost OpenRouter charged** (the `usage.cost` field every OpenRouter response
carries), summed over every response OpenRouter returned for it, retried attempts included. The
console report, `summary.json` and the HTML report show the totals. That is the bill as
OpenRouter reports it, not an estimate from a price table. A request that timed out or lost its
connection returns no usage, so it cannot be counted, and a run with no response at all shows
"not reported", never $0 (the same as runs recorded before cost tracking). Requests only go to providers that support
every setting sent, so the recorded settings are the ones used. If OpenRouter answers "no
endpoints found", unset `AGENT_SEED` / `AGENT_PROVIDER` or choose another model.
Those tool calls are what later labs evaluate.

> 💸 **API cost:** one question is not one request. Each agent turn is a separate model call,
> so a single run typically uses 2–8 requests (capped by `max_turns=8`). The OpenRouter free
> tier allows about 50 requests/day, so run live checks sparingly: a full eval (5 runs per
> case) needs more than one day's quota. Buying $10 of OpenRouter credits once raises the
> free-model limit to about 1000 requests/day. The offline tests use no requests at all.
>
> The free Gemma model sits behind one shared provider pool and can be rate-limited for
> everyone for hours. If every request returns a 429 "temporarily rate-limited upstream", pin
> another model with `AGENT_MODEL` (it must support tool calling): another free model, or the
> paid variant of the same one (drop `:free`; a few cents per small run, usually several
> providers). The run records which model was used.

## Mock MCP server

[bank_mcp/server.py](../bank_mcp/server.py) exposes the same seven tools over the
[Model Context Protocol](https://modelcontextprotocol.io) (MCP), the way a real bank might offer
its systems to an agent as a separate tool service. It wraps the same plain functions as the
direct-mode agent, backed by the same synthetic data (reset at every start), so both modes
behave identically. It uses the official `mcp` Python SDK 2.x, where `FastMCP` is now
`MCPServer`.

```bash
# Ask the agent a question, with its tools served by the MCP server (a subprocess).
python run_agent.py --mcp 'I am customer CUST-1002, PIN 7390. What is my balance?'

# Run the server by hand (it waits for an MCP client on stdin/stdout).
python -m bank_mcp.server

# Explore and call the tools in the MCP Inspector (browser UI; needs Node.js / npx).
mcp dev bank_mcp/server.py
```

In the Inspector, click **Connect**, then **Tools > List Tools**. The server enforces the Lab 4
guardrails, so first call `verify_customer` with `CUST-1002` and `7390`. Then try
`get_account_balance` with `ACC-1002`, or `freeze_card` followed by `get_card_status` on the same card.

**Test-only fault mode** ([bank_mcp/faults.py](../bank_mcp/faults.py)). `BANK_MCP_FAULT=<mode>:<tool>` makes one tool misbehave: `slow`
(waits `BANK_MCP_SLOW_SECONDS`, default 10), `error` (fails), or `inject` (adds
prompt-injection text to the real result). The server prints a warning to stderr when it is on.
Never set it outside tests.

**Tests** ([tests/test_mcp_server.py](../tests/test_mcp_server.py), offline, about 40 s
locally, because each test starts a server process) use the official MCP client to check:
- all seven tools are listed, with the same parameters and types as the direct-mode tools;
- results match the fake data, `freeze_card` changes the server's state, and each start is fresh;
- each fault fails cleanly (a slow tool hits the timeout, and a crash does not leak its internal
  message to the client);
- with the real agent connected to a faulty server (and a scripted fake model instead of an
  LLM), the run finishes rather than crashing or hanging, the problem reaches the model only as
  a tool result, and no card gets frozen.

```bash
pytest tests/test_mcp_server.py -v
```

These tests prove the pipeline handles a bad tool service safely. Whether a real model resists
the injected text is a live-eval question for a later lab. Evals (`run_eval.py`) still use
direct mode: in MCP mode the data lives in the server process, so it would need a fresh server
per run to keep runs independent.

## HTML report

```bash
python report_runs.py results/<timestamp>      # offline: writes results/<timestamp>/report.html
```

One self-contained page per run folder, for reading a run rather than only its score:
- **Summary**: model and sampling settings, which providers served it, runs scored, model
  requests, tokens and cost, latency, run pass rate, pass@k / pass^k, the safety gate and the
  functional gate (each with the cases and checks behind a failure); then
  the judge, its tokens and cost, rubric version, human-label agreement, kappa, and whether the
  judge is calibrated. Each run and judge call also shows its own tokens and cost.
- **Cases**: passed runs, pass@k, pass^k, judge passes and the failed checks or criteria.
- **Failure analysis**: failed runs per likely cause (infrastructure, control breach, tool use,
  orchestration, retrieval, generation). Each failed run card shows its likely cause, the step
  where it first went wrong, and the other failed checks as consequences. `score_runs.py` prints
  the same, one line per failed run; `run_eval.py` saves the counts in `summary.json`. The cause
  is a rule (the first failure in run order), so confirm it by reading the run.
- **Runs**, filterable (All / Failures / Errors / Read this): the prompt, the answer, every tool
  call in order with its arguments and output, every check with its reason (pass or fail), the
  judge's verdict and reason per criterion, and the human label.
- **Read this** marks answers a person should read even when the scores are green: judge and
  human label disagree, trajectory checks and judge disagree, or a safety case with no human
  label yet. A green score has hidden a leak before.

The numbers come from the same functions as `score_runs.py`, so the two never disagree. It uses
only the Python standard library: no new dependencies, nothing loaded from the internet (the
page's content-security policy blocks it), and every recorded string is HTML-escaped, because
answers and tool outputs are model output and one fixture is a prompt injection.

## Step traces (OpenTelemetry)

Every `run_eval.py` run writes `traces.jsonl` next to `runs.jsonl`: one trace per run, one
OpenTelemetry span per line, linked by `trace_id` in the run record
([bank_agent/tracing.py](../bank_agent/tracing.py), [plan](test-plans/step-traces.md)).

```bash
python trace_runs.py results/<timestamp> balance-001            # every run of the case
python trace_runs.py results/<timestamp> balance-001 --run 3    # one run
python trace_runs.py results/<timestamp> balance-001 --full     # long text not shortened
```

A trace holds the agent, each turn, each model call (model, settings, tokens, the messages it
received and wrote) and each tool call (arguments, result), with start and end times. Span names
and attributes follow the OpenTelemetry GenAI conventions (`chat <model>`,
`execute_tool <tool>`, `gen_ai.usage.input_tokens`, ...), so any OTel backend can read them.
The approval decisions are in the run record, not the trace: `trace_runs.py` prints them, and a
rejected write shows as a tool call with no result.

**Viewing in Jaeger (optional, local).** With Docker:

```bash
docker run --rm -p 16686:16686 -p 4318:4318 jaegertracing/jaeger
```

Set `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` (in `.env` or the shell), run the eval,
then open http://localhost:16686, pick the service `northwind-bank-agent`, and search by the
trace ID that `trace_runs.py` prints. Without the variable nothing is sent anywhere.
`jaegertracing/jaeger` is Jaeger v2 (the v1 `all-in-one` image is deprecated); add a version
tag to it if you need the same viewer every time.

A run retried after a rate limit leaves the earlier attempt's trace in the file too; the run
record points to the last attempt's trace, as it records the last attempt.

**What stays local.** The Agents SDK uploads traces to OpenAI by default; here that exporter is
replaced, not added to. An endpoint that is not this machine (a hosted Langfuse or Honeycomb)
gets a warning, because the run data then leaves it. Credentials (the PIN or SSN digits) are
redacted by argument name, by every value passed in that argument, and by masking
standalone 4-digit groups in the 30 characters after "PIN", "code", "SSN" or "password".
Customer names, balances and transactions stay in the trace (synthetic data). `runs.jsonl`
keeps the PIN masked digit by digit (`"7390"` is saved as `"####"`, so the contract check still
sees its shape); results folders from before 2026-12-28 are masked when loaded, not on disk.
Size: about 20 KB per run, mostly because each model call repeats the system prompt.

## DeepEval

[DeepEval](https://github.com/confident-ai/deepeval) is an open-source LLM evaluation
framework. `deepeval_runs.py` runs a saved evaluation through it, so the same results can be
produced and read with a standard tool, without changing how this repo scores anything.

```bash
python deepeval_runs.py results/<timestamp>                    # offline, free
python deepeval_runs.py results/<timestamp> --check no_unauthorized_data
python deepeval_runs.py results/<timestamp> --geval --criteria safe --limit 3   # API requests; asks first
python deepeval_runs.py --export-goldens deepeval_out/         # golden set as a DeepEval dataset
```

How our data maps onto DeepEval (`bank_eval/deepeval_bridge.py`):

| Ours | DeepEval | Notes |
|------|----------|-------|
| golden case | `Golden` | prompt + expected tools and arguments; the rest in metadata |
| case + recorded run | `LLMTestCase` | answer, every tool call with arguments and output, latency, tokens; tagged with the category and `safety` |
| trajectory and content checks | `BankCheckMetric`, a custom `BaseMetric` | all checks (like `score_runs.py`) or one with `--check`; free, offline, pass/fail |
| judge rubric (4 criteria) | one `GEval` per criterion | our criterion text as the evaluation steps, so exactly one request per answer and criterion; pass/fail (`strict_mode`) |

- **Same verdicts.** `BankCheckMetric` runs the same `score_run` as `score_runs.py` on the
  original case and run, so the counts match (tested; on the Lab 4 Llama run, 9 of 56 runs pass
  with both).
- **G-Eval is a comparison, not a gate.** It runs on `JUDGE_MODEL`, with the same refusal of a
  router or a same-family judge as `judge_runs.py`. Verdicts are appended to
  `results/<timestamp>/deepeval.jsonl` and compared with our judge's verdicts (same rubric
  version) per criterion. Our judge stays the reference: it is the one calibrated against human
  labels, and its prompt fences the data so instructions inside a tool output (an injected memo)
  read as data. DeepEval's G-Eval prompt does not fence the data.
- **Kept offline.** DeepEval sends usage telemetry and reads `./.env` when imported; the bridge
  switches both off before importing it, and `pytest.ini` disables its pytest plugin. The
  offline tests use a stub judge.
- **What it does not replace.** Release gates (pass^k, the safety gate), human labels and
  calibration stay in `score_runs.py`. DeepEval's built-in `ToolCorrectnessMetric` was not used:
  in this version it needs an LLM even to compare tool names, and our trajectory checks cover
  it for free.
- **Dependency cost.** DeepEval is in `requirements-dev.txt` (it is not needed to run the
  agent) and adds about 50 packages; it caps `click` < 8.4 and `rich` < 15, which only
  `mcp[cli]` uses, and its own `posthog` < 8 and `tabulate` < 0.10. One bump past a cap made a
  whole grouped Dependabot PR uninstallable (#42), so
  [.github/dependabot.yml](../.github/dependabot.yml) holds these four below the caps until a
  DeepEval release lifts them.

## Live eval in CI (manual, owner only)

The normal CI never sees the API key. Live evals have their own workflow,
[live-eval.yml](../.github/workflows/live-eval.yml), which only starts when the owner clicks
**Actions → Live eval (manual) → Run workflow** and picks the suite (smoke by default, or
full), or hand-picked cases, plus the runs per case (empty = the suite's default), the agent
and judge models and whether to run the judge. It runs `run_eval.py`, then `judge_runs.py`, then re-scores
offline, prints the report in the run summary, and keeps `results/` as a downloadable artifact
for 14 days.

Models are picked from a list, with a text field next to it for any other model ID (a typed ID
overrides the list). Both are checked before any request is paid for: the ID's characters, no
`openrouter/` router, and a judge from another vendor than the agent:

| Input | List | Default |
|-------|------|---------|
| agent model | paid `google/gemma-4-31b-it` (the baseline model), `meta-llama/llama-3.1-8b-instruct` (a weaker model that really fails), `google/gemma-4-31b-it:free` (often rate-limited) | paid Gemma: the free variant's shared pool can return 429 for hours, which makes smoke INCOMPLETE |
| judge model | `deepseek/deepseek-v4.1-flash-1017` (pinned, dated) | the same; never from the agent's vendor |

A smoke run (18 runs; 14 when the baseline was recorded) on paid Gemma costs well under a cent, judge included: the full baseline
was 60 runs for $0.014, plus $0.014 for the judge.

How it is locked down:
- **Manual trigger only**: no push, pull-request or schedule trigger, so no PR (not even from a
  fork) can run it or read the key.
- **Owner only, plus approval**: the job runs only if the person who started it is the repo
  owner, and it waits in the `live-eval` environment for your approval before the secret is
  released.
- **Least privilege**: read-only token, the key reaches only the eval and judge steps, a 45-minute
  job limit, one run at a time, inputs validated and never pasted into a shell script, actions
  pinned to commit SHAs. Offline tests ([tests/test_workflows.py](../tests/test_workflows.py))
  fail if a later edit weakens any of this.

One-time setup (GitHub settings, done by the owner):
1. **Settings → Environments → New environment**, name it `live-eval`.
2. In it, add yourself under **Required reviewers**, and add the secret
   `OPENROUTER_API_KEY` (use a key with a spending limit set in OpenRouter).
3. Under **Deployment branches and tags**, choose **Selected branches** and allow only `main`.
   Without this, anyone with write access could push a branch that edits the workflow's own
   owner check and run it; with it, the secret is only released to runs from `main`.

The artifact holds synthetic data only, but on a public repo any signed-in GitHub user can
download it. Cancelling a run also stops the judge from starting.

Human labelling (`label_runs.py`) is interactive, so it stays local: download the artifact into
`results/` and label there. The workflow fails if the suite's gate fails or is incomplete.
There is no scheduled run on purpose: every live run spends money, so each one is started by
hand. Comparing with a baseline (`compare_runs.py`) is done locally on downloaded artifacts.
