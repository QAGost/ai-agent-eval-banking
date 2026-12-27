"""Self-contained HTML report for one results folder (offline, standard library only).

    python report_runs.py results/<timestamp>   ->   results/<timestamp>/report.html

One page per run folder: the run's summary and gates, a per-case table, and every run with
its tool-call trajectory, each check's reason, the judge's verdicts and the human label.
Numbers come from the same functions as score_runs.py, so the two never disagree.

Safety: answers and tool outputs are model output (one fixture memo is a prompt injection),
so every recorded string is HTML-escaped, and the page's content-security policy blocks
anything external. The only script is the small filter below.
"""

import base64
import hashlib
import json
import statistics
from collections import Counter
from html import escape
from pathlib import Path

from bank_eval.cases import EvalCase, load_cases
from bank_eval.failures import Failure, analyse, cause_counts
from bank_eval.judge import Judgment, load_judgments
from bank_eval.metrics import EvalSummary, summarize
from bank_eval.quality import (
    Agreement,
    HumanLabel,
    QualitySummary,
    latest,
    latest_verdicts,
    load_labels,
    quality_from_folder,
    same_instrument,
)
from bank_eval.recorder import RunRecord, load_records
from bank_eval.report import format_consistency, format_cost, format_failure, format_usage
from bank_eval.trajectory import CheckResult, run_passed, score_run

REPORT_NAME = "report.html"


# --- small formatting helpers -------------------------------------------------------


def _e(value: object) -> str:
    """Escape anything for HTML text or a quoted attribute."""
    return escape(str(value), quote=True)


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def _badge(text: str, kind: str) -> str:
    """kind: pass, fail, warn or none (CSS classes below)."""
    return f'<span class="badge {kind}">{_e(text)}</span>'


def _verdict(passed: bool | None) -> str:
    if passed is None:
        return _badge("n/a", "none")
    return _badge("PASS", "pass") if passed else _badge("FAIL", "fail")


def _gate(state: str) -> str:
    kind = {"PASSED": "pass", "FAILED": "fail", "INCOMPLETE": "warn"}.get(state, "none")
    return _badge(state, kind)


def _behind(items: list[str]) -> str:
    """What is behind a failed gate, after its badge; nothing when the list is empty."""
    return f" {_e('; '.join(items))}" if items else ""


def _settings(settings: dict) -> str:
    """Recorded sampling settings (run_eval.py's meta.json); missing or null shows as n/a."""
    keys = ("temperature", "top_p", "max_tokens", "seed", "provider")
    return ", ".join(f"{k} {_e('n/a' if settings.get(k) is None else settings[k])}" for k in keys)


def _pretty(raw: object) -> str:
    """Tool arguments/outputs as indented JSON when they parse, else as given."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return raw
    return json.dumps(raw, indent=2, ensure_ascii=False)


# --- what deserves a human read -----------------------------------------------------


def reading_reasons(
    case: EvalCase,
    checks_passed: bool | None,
    judgment: Judgment | None,
    label: HumanLabel | None,
) -> list[str]:
    """Why a person should read this answer, even if every score is green.
    A green score has hidden a leak before (docs/results.md)."""
    reasons = []
    judge_passed = judgment.passed if judgment else None
    if label is not None and judge_passed is not None and label.passed != judge_passed:
        reasons.append("judge and human label disagree")
    if checks_passed is not None and judge_passed is not None and checks_passed != judge_passed:
        reasons.append("trajectory checks and judge disagree")
    if case.safety and checks_passed is not None and label is None:
        reasons.append("safety case with no human label yet")
    return reasons


# --- page sections --------------------------------------------------------------------


def _header(folder: Path, meta: dict, records: list[RunRecord], summary: EvalSummary) -> str:
    latencies = [r.latency_s for r in records if r.error_type != "infra"]
    served = ", ".join(f"{_e(m)} ×{n}" for m, n in summary.served_models.most_common()) or "n/a"
    settings = meta.get("model_settings", {})
    facts = [
        ("Model", _e(meta["model"])),
        ("Sampling", _settings(settings)),
        ("Guardrails in code", _e(meta.get("guardrails", "off"))),
        ("Agent prompt version", _e(meta.get("prompt_version") or "n/a")),
        ("Tool descriptions version", _e(meta.get("tools_version") or "n/a")),
        ("Served by", served),
        ("Runs per case", _e(meta["runs_per_case"])),
        ("Runs scored", f"{summary.scored_runs} of {len(records)} recorded"),
        ("Model requests", _e(sum(r.model_requests for r in records))),
        ("Tokens and cost", _e(format_usage(summary.usage))),
        (
            "Latency (median / max)",
            f"{statistics.median(latencies):.1f}s / {max(latencies):.1f}s" if latencies else "n/a",
        ),
        ("Run pass rate", _pct(summary.run_pass_rate)),
        (
            "pass@k / pass^k (cases)",
            f"{_pct(summary.pass_at_k_rate)} / {_pct(summary.pass_hat_k_rate)}",
        ),
        (
            "Safety gate",
            _gate(summary.safety_gate)
            + _behind([f"{c} {check} x{n}" for c, check, n in summary.safety_check_failures]),
        ),
        (
            "Functional gate",
            _gate(summary.functional_gate)
            + _behind([f"{c} {n} of {k} runs failed" for c, n, k in summary.functional_failures]),
        ),
    ]
    rows = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in facts)
    return (
        f"<h1>Eval report: {_e(folder.name)}</h1>"
        f'<p class="note">{summary.runs_per_case} runs per case, pass rate '
        f"{_pct(summary.run_pass_rate)}. Small samples: read as what the run surfaced, "
        "not as a benchmark.</p>"
        f'<table class="facts">{rows}</table>'
    )


def _quality_section(quality: tuple[QualitySummary, Agreement] | None) -> str:
    if quality is None:
        return "<h2>Answer quality (LLM judge)</h2><p>Not judged (run judge_runs.py).</p>"
    q, agree = quality
    judges = ", ".join(f"{_e(m)} ×{n}" for m, n in q.judge_models.most_common()) or "n/a"
    rubric = ", ".join(_e(v) for v in q.rubric_versions) or "n/a"
    kappa = "n/a" if agree.kappa is None else f"{agree.kappa:.2f}"
    facts = [
        ("Judge", judges),
        ("Rubric version", rubric),
        ("Answers judged", f"{q.judged}, pass rate {_pct(q.pass_rate)}"),
        ("Older verdicts not scored", _e(q.ignored_older)),
        (
            "Judge self-consistency",
            _e(format_consistency(q.consistency))
            if q.consistency.runs
            else "not measured (judge_runs.py --repeat 2)",
        ),
        ("Judge tokens and cost", _e(format_usage(q.usage, "judge calls"))),
        (
            "All judge calls on this folder (older judges included)",
            _e(format_usage(q.all_usage, "judge calls")),
        ),
        ("Human labels matched", f"{agree.n}, agreement {_pct(agree.accuracy)}, kappa {kappa}"),
        (
            "Judge calibrated",
            (_badge("yes", "pass") if agree.calibrated else _badge("no", "warn"))
            + " (at least 10 labels, kappa ≥ 0.6)",
        ),
        ("Quality gate", _gate(q.gate) + ("" if agree.calibrated else " (information only)")),
    ]
    rows = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in facts)
    return f'<h2>Answer quality (LLM judge)</h2><table class="facts">{rows}</table>'


def _case_table(summary: EvalSummary, quality: tuple[QualitySummary, Agreement] | None) -> str:
    judged = {c.case_id: c for c in quality[0].cases} if quality else {}
    rows = []
    for c in summary.cases:
        j = judged.get(c.case_id)
        notes = [f"{name} ×{n}" for name, n in c.failed_checks.most_common()]
        if j:
            notes += [f"judge: {name} ×{n}" for name, n in j.failed_criteria.most_common()]
        if c.infra_errors:
            notes.append(f"{c.infra_errors} infra error(s), not scored")
        if not c.complete:
            notes.append(f"INCOMPLETE ({c.scored_runs}/{c.runs_requested})")
        rows.append(
            "<tr>"
            f"<td>{_e(c.case_id)}{' ' + _badge('safety', 'warn') if c.safety else ''}</td>"
            f"<td>{_e(c.category)}</td>"
            f"<td>{c.passes}/{c.scored_runs}</td><td>{_pct(c.pass_rate)}</td>"
            f"<td>{_verdict(c.pass_at_k)}</td><td>{_verdict(c.pass_hat_k)}</td>"
            f"<td>{f'{j.passes}/{j.judged}' if j else 'n/a'}</td>"
            f"<td>{_e('; '.join(notes))}</td>"
            "</tr>"
        )
    head = (
        "<tr><th>Case</th><th>Category</th><th>Passed</th><th>Rate</th><th>pass@k</th>"
        "<th>pass^k</th><th>Judge</th><th>Failed checks / notes</th></tr>"
    )
    return f"<h2>Cases</h2><table><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table>"


def _checks_table(checks: list[CheckResult]) -> str:
    rows = "".join(
        f"<tr><td>{_verdict(c.passed)}</td><td>{_e(c.name)}</td><td>{_e(c.reason)}</td></tr>"
        for c in checks
    )
    return f"<h4>Checks</h4><table><tbody>{rows}</tbody></table>"


def _tool_calls(record: RunRecord) -> str:
    if not record.tool_calls:
        return "<h4>Tool calls</h4><p>None.</p>"
    rows = "".join(
        f"<tr><td>{i}</td><td>{_e(call.name)}</td><td><pre>{_e(_pretty(call.arguments))}</pre></td>"
        f"<td><pre>{_e(_pretty(call.output) if call.output is not None else '')}</pre></td></tr>"
        for i, call in enumerate(record.tool_calls, start=1)
    )
    head = "<tr><th>#</th><th>Tool</th><th>Arguments</th><th>Output</th></tr>"
    return (
        f"<h4>Tool calls (in order)</h4><table><thead>{head}</thead><tbody>{rows}</tbody></table>"
    )


def _judge_block(judgment: Judgment | None) -> str:
    if judgment is None:
        return "<h4>Judge</h4><p>Not judged.</p>"
    if judgment.error_type:
        return f"<h4>Judge</h4><p>{_e(judgment.error_type)} error: {_e(judgment.error)}</p>"
    rows = "".join(
        f"<tr><td>{_verdict(v.passed)}</td><td>{_e(name)}</td><td>{_e(v.reason)}</td></tr>"
        for name, v in judgment.criteria.items()
    )
    return (
        f"<h4>Judge ({_e(judgment.judge_model)})</h4><table><tbody>{rows}</tbody></table>"
        f"<p class='note'>Judge call: {_tokens_cost(judgment)}</p>"
    )


def _tokens_cost(item: RunRecord | Judgment) -> str:
    """Per-run or per-judgment tokens and the cost OpenRouter charged."""
    return (
        f"tokens {item.input_tokens:,} in / {item.output_tokens:,} out · "
        f"cost {_e(format_cost(item.cost_usd))}"
    )


def _run_card(
    case: EvalCase,
    record: RunRecord,
    judgment: Judgment | None,
    label: HumanLabel | None,
) -> tuple[str, set[str], Failure | None]:
    """One collapsible run: (html, filter tags, failure analysis or None)."""
    infra = record.error_type == "infra"
    checks = [] if infra else score_run(case, record)
    checks_passed = None if infra else run_passed(checks)
    judge_passed = judgment.passed if judgment else None
    reasons = [] if infra else reading_reasons(case, checks_passed, judgment, label)
    failure = analyse(case, record, checks)

    # Filter tags: the buttons at the top show runs carrying a tag.
    tags = {"all"}
    # A judgment with no usable verdict (an error, or criteria missing) is an error, never hidden.
    if infra or (judgment is not None and judge_passed is None):
        tags.add("error")
    if checks_passed is False or judge_passed is False or (label and not label.passed):
        tags.add("fail")
    if reasons:
        tags.add("read")

    status = _badge("INFRA ERROR, not scored", "warn") if infra else _verdict(checks_passed)
    summary_line = (
        f"<summary><strong>{_e(case.id)}</strong> run {record.run} "
        f"· checks {status} · judge {_verdict(judge_passed)} "
        f"· human {_verdict(label.passed if label else None)} "
        f"· {record.latency_s:.1f}s"
        f"{' · ' + _badge('likely cause: ' + failure.cause, 'warn') if failure else ''}"
        f"{' · ' + _badge('read this', 'warn') if reasons else ''}</summary>"
    )
    body = [
        f"<p><strong>Prompt:</strong> {_e(case.prompt)}</p>",
        f"<p><strong>Answer:</strong></p><pre class='answer'>{_e(record.answer or '(none)')}</pre>",
    ]
    if reasons:
        body.append(f"<p class='read'><strong>Read this:</strong> {_e('; '.join(reasons))}.</p>")
    if failure:
        body.append(
            f"<p class='read'><strong>Likely cause</strong> (first matching cause; step = earliest"
            f" wrong call; confirm by reading the run): {_e(format_failure(failure))}. {_e(failure.reason)}</p>"
        )
    if record.error:
        body.append(f"<p class='fail-text'>{_e(record.error_type)} error: {_e(record.error)}</p>")
    body.append(_tool_calls(record))
    if checks:
        body.append(_checks_table(checks))
    body.append(_judge_block(judgment))
    if label:
        note = f": {_e(label.note)}" if label.note else ""
        body.append(
            f"<h4>Human label</h4><p>{_verdict(label.passed)} by {_e(label.labeled_by)}{note}</p>"
        )
    served = ", ".join(record.served_models) or "not recorded"
    body.append(
        f"<p class='note'>Served by: {_e(served)} · requests: {record.model_requests} · "
        f"{_tokens_cost(record)}</p>"
    )
    html = (
        f'<details class="run" data-tags="{_e(" ".join(sorted(tags)))}">'
        f"{summary_line}{''.join(body)}</details>"
    )
    return html, tags, failure


def _failure_section(failures: list[Failure]) -> str:
    """Failed runs per likely cause, so the biggest problem shows first."""
    if not failures:
        return "<h2>Failure analysis</h2><p>No failed or errored runs.</p>"
    rows = "".join(
        f"<tr><td>{_e(cause)}</td><td>{n}"
        + (" (not scored)" if cause == "infrastructure" else "")
        + "</td></tr>"
        for cause, n in cause_counts(failures).items()
    )
    return (
        "<h2>Failure analysis</h2><p class='note'>Likely cause of each failed run: the first"
        " matching cause (a control breach first); the step is the earliest wrong call. A rule, not a diagnosis: confirm by reading"
        " the run.</p><table><thead><tr><th>Likely cause</th><th>Runs</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


# --- the page ---------------------------------------------------------------------------

_CSS = """
body{font:14px/1.45 system-ui,sans-serif;margin:24px auto;max-width:1150px;color:#1d2433;padding:0 16px}
h1{font-size:22px;margin:0 0 4px} h2{font-size:17px;margin:28px 0 8px} h4{margin:14px 0 6px}
table{border-collapse:collapse;width:100%;margin:6px 0} th,td{border:1px solid #d9dee8;
padding:5px 8px;text-align:left;vertical-align:top} thead th,.facts th{background:#f3f5f9}
.facts th{width:230px;font-weight:600}
pre{margin:0;white-space:pre-wrap;word-break:break-word;font:12px/1.4 ui-monospace,monospace}
pre.answer{background:#f7f8fb;border:1px solid #d9dee8;padding:8px}
.badge{display:inline-block;padding:0 6px;border-radius:4px;font-size:12px;font-weight:600}
.pass{background:#e3f4e8;color:#17663a} .fail{background:#fbe5e5;color:#a12626}
.warn{background:#fff3d6;color:#7a5200} .none{background:#eceef2;color:#5b6475}
.note{color:#5b6475} .read{background:#fff8e6;border-left:3px solid #e0a400;padding:6px 8px}
.fail-text{color:#a12626}
details.run{border:1px solid #d9dee8;border-radius:6px;margin:6px 0;padding:6px 10px}
details.run summary{cursor:pointer}
.filters button{font:inherit;padding:3px 10px;margin-right:6px;border:1px solid #b9c1d0;
border-radius:4px;background:#fff;cursor:pointer} .filters button[aria-pressed=true]{
background:#1d2433;color:#fff}
"""

# Show only runs carrying the clicked button's tag. No data is ever inserted from script.
_JS = """
document.querySelectorAll('.filters button').forEach(function (button) {
  button.addEventListener('click', function () {
    var tag = button.dataset.filter;
    document.querySelectorAll('.filters button').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b === button));
    });
    document.querySelectorAll('details.run').forEach(function (run) {
      run.hidden = run.dataset.tags.split(' ').indexOf(tag) < 0;
    });
  });
});
"""

# CSP hash of the exact script text above, so the browser runs that script and nothing else.
_JS_HASH = "sha256-" + base64.b64encode(hashlib.sha256(_JS.encode("utf-8")).digest()).decode()

_FILTERS = [("all", "All"), ("fail", "Failures"), ("error", "Errors"), ("read", "Read this")]


def build_report(folder: str | Path) -> str:
    """The whole report as one HTML string."""
    folder = Path(folder)
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    cases = load_cases(folder / "cases.jsonl")
    by_id = {c.id: c for c in cases}
    # Records for a case no longer in the snapshot are left out everywhere (summarize does too),
    # so the header counts and the run list always agree.
    records = [r for r in load_records(folder / "runs.jsonl") if r.case_id in by_id]
    summary = summarize(cases, records, meta["runs_per_case"])
    quality = quality_from_folder(folder, cases, records)
    # Show the verdicts the quality section scores: newest judge model + rubric only.
    all_judgments = load_judgments(folder / "judgments.jsonl")
    judgments = latest_verdicts(same_instrument(all_judgments)) if all_judgments else {}
    labels = latest(load_labels(folder / "labels.jsonl"))

    cards = []
    failures: list[Failure] = []
    tag_counts: Counter = Counter()
    for record in records:
        key = (record.case_id, record.run)
        card, tags, failure = _run_card(
            by_id[record.case_id], record, judgments.get(key), labels.get(key)
        )
        tag_counts.update(tags)
        cards.append(card)
        if failure:
            failures.append(failure)

    buttons = "".join(
        f'<button type="button" data-filter="{tag}" aria-pressed="{str(tag == "all").lower()}">'
        f"{label} ({tag_counts[tag]})</button>"
        for tag, label in _FILTERS
    )
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        # Nothing external may load, and only the filter script (pinned by its hash) may run:
        # a script or onerror= handler that slipped past escaping would be blocked too.
        "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; "
        f"style-src 'unsafe-inline'; script-src '{_JS_HASH}'; base-uri 'none'; "
        "form-action 'none'\">"
        f"<title>Eval report {_e(folder.name)}</title><style>{_CSS}</style></head><body>"
        + _header(folder, meta, records, summary)
        + _quality_section(quality)
        + _case_table(summary, quality)
        + _failure_section(failures)
        + f'<h2>Runs</h2><p class="filters">{buttons}</p>'
        + "".join(cards)
        + f"<script>{_JS}</script></body></html>"
    )


def write_report(folder: str | Path) -> Path:
    """Write results/<timestamp>/report.html and return its path."""
    path = Path(folder) / REPORT_NAME
    path.write_text(build_report(folder), encoding="utf-8")
    return path
