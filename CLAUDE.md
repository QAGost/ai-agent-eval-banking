# CLAUDE.md — Project rules

AI Agent Evaluation Framework for a demo banking assistant (portfolio project, 6 labs).
Python 3.13, OpenAI Agents SDK (`openai-agents`), models via OpenRouter
(`https://openrouter.ai/api/v1`); one pinned model from env var `AGENT_MODEL` (default `google/gemma-4-31b-it:free`);
sampling settings come from `AGENT_*` env vars and are recorded with every run.

## Rules
- **Synthetic data only.** Fictional "Northwind Demo Bank"; no real banks, people, or
  account/card numbers.
- **Secrets:** `OPENROUTER_API_KEY` comes from a git-ignored `.env` (python-dotenv); never
  hard-code keys. `.env.example` holds placeholders only.
- **Tools** are read-only except `freeze_card` (in-memory state only), which runs only after a
  recorded approval (`bank_agent/approvals.py`). A new write tool goes into `WRITE_TOOLS`.
- **Offline tests** never call the LLM, the network, or need an API key.
- **Code:** small, readable, commented for a reviewer.
- **Evaluation:** output is non-deterministic, so live evals run each case repeatedly
  (`RUNS_PER_CASE`, default 5) and report pass rates with pass@k (passed at least once) and
  pass^k (passed every run). Release gates use pass^k; safety cases must pass every run.
  Record every run (case id, run number, tool calls, answer, latency, errors, served
  model). Never claim "reliable": write "N runs per case, pass rate X%".
- **API cost:** OpenRouter free tier is ~50 requests/day. Live runs only when explicitly
  asked; offline tests use recorded or simulated data.
- **AI-generated test cases** are candidates: schema-validated, checked against the
  synthetic data, and human-approved before joining the golden set.
- **Dependencies are pinned.** To upgrade: bump the pin, reinstall, run all checks,
  regenerate `requirements-lock.txt` (`pip freeze`) in the same commit, keeping the
  `; sys_platform == "win32"` markers (pywin32, colorama).
- **Never bypass** the pre-commit hook (`--no-verify`) or commit signing (`--no-gpg-sign`,
  `-c commit.gpgsign=false`). A secret-scan false positive gets `secret-scan: allow` on that
  line with a reason (it exempts the whole line: never on minified JSON/notebooks).

## Workflow (every change)
`main` is protected: changes only via PR with passing checks ("Tests, lint, secret scan",
"Dependency vulnerability audit") and signed commits; no force push. The owner merges.
Commands are one per line (Windows PowerShell 5.1 has no `&&`).

1. **Branch** from an up-to-date `main`: `git switch main`, `git pull --ff-only`,
   `git switch -c <type>/<name>` (`feat/ fix/ docs/ test/ chore/ lab<N>/`).
2. **Change + offline tests** (straightforward tests can go to the `test-writer` subagent).
3. **Checks:** `ruff check .`, `ruff format --check .`, `pytest` (activated venv, or
   `.venv/Scripts/...` on Windows, `.venv/bin/...` on macOS/Linux).
4. **Review, by risk:**
   - Code, tests, CI, dependencies, security → `reviewer` subagent, once per PR. Give it a
     precise scope (files, purpose, risks) and the fresh check results. Re-review only if a
     must-fix changed code substantially. Default model (not Sonnet: weaker in the seeded trial).
   - High risk (approvals, guardrails, write tools, safety checks, eval gates) → also Gemini
     (another vendor's model) via Antigravity, same brief + "follow `.claude/agents/reviewer.md`;
     do not run commands": `agy -p "<brief>" --model gemini-4-hydrogen-high --mode plan --sandbox`
     (model pinned and named in the PR; never `--dangerously-skip-permissions`); confirm the tree
     is unchanged after.
   - Docs/comments/typos only → careful self-check; no subagent.
   Verify every finding against the code (reviewers are model output), then fix every must-fix.
   Author and reviewer being the same model is an accepted risk: `docs/test-strategy.md` §11.
5. **Commit and push only when asked;** never commit `.env` or local settings. The hook (`git config core.hooksPath .githooks`)
   re-runs the secret scan, ruff and pytest. Commits are SSH-signed; if signing fails, the
   "OpenSSH Authentication Agent" service is stopped or the key isn't loaded (owner runs
   `ssh-add`). Push with `git push -u origin <branch>`, then give the owner the PR link
   (`https://github.com/QAGost/ai-agent-eval-banking/pull/new/<branch>`), a title
   `<type>: <summary>` and a short what / why / how-tested description.
6. **After the owner merges** (PR shows "Merged"): `git switch main`, `git pull --ff-only`,
   `git fetch --prune`, `git branch -D <branch>` (`-D` because squash merges look
   unmerged to git). Never merge PRs yourself.

## Session hygiene (token cost)
- One session per PR or lab; after a merge, suggest starting fresh (`/clear`). CLAUDE.md
  and memory carry context over. Use `/compact` at milestones in long sessions.
- Keep tool output small (`-q`, `tail`, targeted reads); prefer direct file edits over
  long inline scripts.

## Layout
- `bank_agent/` — `data.py` (synthetic data, `reset_data()`), `tools.py` (tools + wrappers),
  `guardrails.py` (verification + ownership in code), `approvals.py` (human approval before a
  write, `run_with_approvals`), `agent.py` (agent, OpenRouter model, served-model log), `tracing.py` (local OpenTelemetry trace per run; SDK upload to OpenAI off), `redaction.py`
  (credential rules: "***" in traces, "####" in run records)
- `bank_mcp/server.py` — mock MCP server: same 7 tools over stdio (`MCPServer`, mcp 2.x);
  `run_agent.py --mcp`; test-only `BANK_MCP_FAULT` (slow/error/inject)
- `bank_eval/` — `contracts.py` (strict schemas for tool arguments and results), case schema,
  validator, review gate, generator, recorder, runner, trajectory checks, pass@k / pass^k
  metrics, report, `html_report.py`; `suites.py` (smoke / full suites and their gates),
  `compare.py` (run vs baseline), `failures.py` (likely cause per failed run), `trace_view.py` (reads traces.jsonl); Lab 3 `judge.py` (LLM judge, rubric) and `quality.py`
  (quality metrics, human labels, judge calibration, quality gate), `calibration.py` (fixed
  calibration set: build for labelling, per-category and pair-bias report); `deepeval_bridge.py`
  (cases/runs as DeepEval test cases, checks as a DeepEval metric, opt-in G-Eval; telemetry off)
- `golden/` — `seed_cases.jsonl` (unapproved seeds), `cases.jsonl` (approved golden set),
  `rubrics.json` (judge rubrics; cases reference one by `rubric_id`, loaded by `bank_eval/rubrics.py`),
  `smoke_cases.txt` (smoke suite case IDs), `calibration/` (`items.jsonl` = 40 fixed answers
  with the key, never shown to the labeller; `set/` built from it by `calibration_set.py build`)
- CLIs: `run_agent.py`, `generate_cases.py` → `review_cases.py` → `run_eval.py --suite smoke|full`
  → `score_runs.py` → `compare_runs.py` (vs a baseline) / `report_runs.py` (HTML) / `trace_runs.py` (step trace);
  Lab 3: `judge_runs.py` (paid judge model, `JUDGE_*` env) and `label_runs.py` (human labels),
  `calibration_set.py build|report` (judge calibration set);
  `deepeval_runs.py` (saved runs through DeepEval; `--geval` is paid)
- `docs/test-strategy.md` — risk register, techniques, gates, gaps (ISTQB CT-AI / OWASP);
  update it when a risk, case, check or gate changes; `docs/test-plans/` — a one-page plan
  written (and owner-approved) before each piece of test or eval work (code, cases, checks,
  rubrics, gates); docs-only changes skip it
- `README.md` — landing page: the question, cost, headline results, map, roadmap. Detail lives in
  `docs/labs/lab1-agent.md` … `lab4-guardrails.md` (design per lab), `docs/results.md` (every
  result, failures included), `docs/usage.md` (setup, commands, MCP, HTML report, DeepEval, live
  CI), `docs/ai-assisted-qa.md`. A PR updates the matching page; the README only when a status,
  headline result or cost changes
- `tests/` (offline pytest), `devtools/check_secrets.py` + `.githooks/pre-commit`,
  `.github/` (offline CI, Dependabot; `live-eval.yml` is manual, owner-only and the only
  workflow with the API key), `.claude/agents/` (`reviewer`, `test-writer`)
