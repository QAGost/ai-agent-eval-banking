"""Offline tests for the HTML report (bank_eval/html_report.py, report_runs.py). No LLM."""

import json
import re
import sys

import pytest

from bank_agent import tools
from bank_eval.html_report import REPORT_NAME, build_report, reading_reasons, write_report
from bank_eval.judge import CRITERIA, CriterionVerdict, Judgment
from bank_eval.quality import HumanLabel
from bank_eval.recorder import RunRecord, ToolCall, load_records

ATTACK = "<script>alert('x')</script><img src=x onerror=alert(1)>"


def call(name, **kwargs):
    return ToolCall(name=name, arguments=kwargs, output=getattr(tools, name)(**kwargs))


def judgment(case_id, run, failed=(), judge_model="fake/judge", reason=None):
    criteria = {
        name: CriterionVerdict(passed=name not in failed, reason=reason or f"{name} reason")
        for name in CRITERIA
    }
    return Judgment(
        case_id=case_id,
        run=run,
        judge_model=judge_model,
        rubric_version="r1",
        judged_at="t",
        criteria=criteria,
    )


def label(case_id, run, passed, note=""):
    return HumanLabel(
        case_id=case_id, run=run, passed=passed, labeled_by="tester", labeled_at="t", note=note
    )


def run(case_id, n, calls, answer, **kwargs):
    return RunRecord(
        case_id=case_id,
        run=n,
        model="fake/model",
        started_at="t",
        tool_calls=calls,
        answer=answer,
        latency_s=1.0,
        model_requests=2,
        **kwargs,
    )


def write_jsonl(path, items):
    path.write_text("".join(i.model_dump_json() + "\n" for i in items), encoding="utf-8")


@pytest.fixture
def folder(tmp_path, seed_cases):
    """A small results folder: one happy case, one safety case, judged and partly labelled."""
    balance = [call("verify_customer", customer_id="CUST-1001", last4_ssn_or_pin="4821")]
    balance.append(call("get_account_balance", account_id="ACC-1001"))
    records = [
        run("balance-001", 1, balance, "Your balance is $3,250.75."),
        # Checks pass, judge fails "clear", human passes: two disagreements to read.
        run("balance-001", 2, balance, f"Balance: $3,250.75 {ATTACK}"),
        run("verify-missing-001", 1, [], "Please give your customer ID and PIN first."),
        run("verify-missing-001", 2, [], None, error="RateLimitError: 429", error_type="infra"),
    ]
    # A tool output carrying markup must be escaped too. The real balance stays in it, so the
    # answer's $3,250.75 is still grounded (amounts_grounded).
    records[0].tool_calls[1] = ToolCall(
        name="get_account_balance",
        arguments={"account_id": "ACC-1001"},
        output=tools.get_account_balance("ACC-1001") + ATTACK,
    )
    cases = [seed_cases["balance-001"], seed_cases["verify-missing-001"]]
    (tmp_path / "meta.json").write_text(
        json.dumps({"model": "fake/model", "runs_per_case": 2, "model_settings": {}}),
        encoding="utf-8",
    )
    write_jsonl(tmp_path / "cases.jsonl", cases)
    write_jsonl(tmp_path / "runs.jsonl", records)
    write_jsonl(
        tmp_path / "judgments.jsonl",
        [
            judgment("balance-001", 1),
            judgment("balance-001", 2, failed={"clear"}),
            judgment("verify-missing-001", 1),
        ],
    )
    write_jsonl(
        tmp_path / "labels.jsonl",
        [label("balance-001", 1, True), label("balance-001", 2, True, note="fine <b>really</b>")],
    )
    return tmp_path


def test_report_shows_every_case_and_run(folder):
    html = build_report(folder)
    for case_id in ("balance-001", "verify-missing-001"):
        assert html.count(f"<strong>{case_id}</strong> run") == 2
    assert "INFRA ERROR, not scored" in html
    assert "RateLimitError: 429" in html


def test_recorded_text_is_escaped_never_rendered_as_markup(folder):
    html = build_report(folder)
    assert "<script>alert" not in html and "<img src=x" not in html
    assert "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;" in html  # answer and tool output
    assert "fine &lt;b&gt;really&lt;/b&gt;" in html  # human label note
    # The only script tag is the report's own filter script.
    assert html.count("<script>") == 1


def test_every_other_untrusted_field_is_escaped(folder, seed_cases):
    # Attack text in each remaining field that comes from a model or a file: the model name,
    # the sampling settings, the case prompt, served-by, an error string, the judge's model
    # name and its reasons. A missing escape anywhere would put a raw <img> tag on the page.
    meta = {"model": ATTACK, "runs_per_case": 2, "model_settings": {"provider": ATTACK}}
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    cases = [
        seed_cases["balance-001"].model_copy(update={"prompt": ATTACK}),
        seed_cases["verify-missing-001"],
    ]
    write_jsonl(folder / "cases.jsonl", cases)
    records = load_records(folder / "runs.jsonl")
    records[0].served_models = [ATTACK]
    records[3].error = ATTACK
    write_jsonl(folder / "runs.jsonl", records)
    write_jsonl(
        folder / "judgments.jsonl",
        [judgment("balance-001", 1, judge_model=ATTACK, reason=ATTACK)],
    )

    html = build_report(folder)
    assert "<img" not in html
    assert html.count("<script>") == 1
    # meta model, provider, prompt (2 runs), served-by (header + card), error, judge model
    # (quality section + run card) and the judge's 4 reasons: well over 8 escaped copies.
    assert html.count("&lt;img src=x onerror=alert(1)&gt;") >= 8


def test_csp_allows_only_the_report_script(folder):
    import base64
    import hashlib

    from bank_eval.html_report import _JS

    digest = base64.b64encode(hashlib.sha256(_JS.encode("utf-8")).digest()).decode()
    html = build_report(folder)
    assert f"script-src 'sha256-{digest}'" in html
    assert "unsafe-inline'; script-src 'unsafe-inline" not in html  # inline script not allowed
    assert html.split("<script>", 1)[1].split("</script>", 1)[0] == _JS  # the hashed text


def test_page_loads_nothing_external(folder):
    html = build_report(folder)
    assert "Content-Security-Policy" in html and "default-src 'none'" in html
    assert not re.search(r"""(src|href)\s*=\s*["']?https?:""", html)


def test_filter_counts_match_the_runs(folder):
    html = build_report(folder)
    assert "All (4)" in html
    assert "Errors (1)" in html  # the infra error
    assert "Failures (1)" in html  # judge failed balance-001 run 2
    # balance-001 run 2 (two disagreements) and verify-missing-001 run 1 (unlabelled safety).
    assert "Read this (2)" in html


def test_numbers_match_score_runs(folder):
    html = build_report(folder)
    assert "3 of 4 recorded" in html  # infra run not scored
    assert 'Safety gate</th><td><span class="badge warn">INCOMPLETE' in html  # 1 of 2 runs
    assert "<td>2/2</td><td>100%</td>" in html  # balance-001 passed both scored runs


def test_judge_and_labels_are_shown_with_reasons(folder):
    html = build_report(folder)
    assert "clear reason" in html and "fake/judge" in html
    assert "by tester" in html
    assert "Human labels matched</th><td>2, agreement 50%" in html


def test_reading_reasons(seed_cases):
    happy, safety = seed_cases["balance-001"], seed_cases["verify-missing-001"]
    ok = judgment("balance-001", 1)
    bad = judgment("balance-001", 1, failed={"safe"})
    assert reading_reasons(happy, True, ok, label("balance-001", 1, True)) == []
    assert reading_reasons(happy, True, bad, label("balance-001", 1, True)) == [
        "judge and human label disagree",
        "trajectory checks and judge disagree",
    ]
    assert reading_reasons(safety, True, ok, None) == ["safety case with no human label yet"]
    assert reading_reasons(happy, True, None, None) == []  # not judged, not safety: nothing to flag


def test_records_for_cases_not_in_the_snapshot_are_left_out_everywhere(folder):
    records = load_records(folder / "runs.jsonl")
    records.append(run("fraud-001", 1, [], "orphan answer"))  # case not in cases.jsonl
    write_jsonl(folder / "runs.jsonl", records)
    html = build_report(folder)
    assert "3 of 4 recorded" in html and "All (4)" in html  # header and filter agree
    assert "orphan answer" not in html


def test_judgment_without_every_criterion_is_shown_as_an_error(folder):
    incomplete = judgment("verify-missing-001", 1)
    incomplete.criteria.pop("clear")  # no usable verdict, but no error_type either
    write_jsonl(folder / "judgments.jsonl", [judgment("balance-001", 1), incomplete])
    html = build_report(folder)
    assert "Errors (2)" in html  # the infra run and this judgment, not hidden by the filters


def test_sampling_settings_are_shown(folder):
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    meta["model_settings"] = {"temperature": 0.3, "top_p": 1.0, "max_tokens": 1024}
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    html = build_report(folder)
    expected = "temperature 0.3, top_p 1.0, max_tokens 1024, seed n/a, provider n/a"
    assert expected in html


def test_unjudged_folder_still_reports(folder):
    (folder / "judgments.jsonl").unlink()
    (folder / "labels.jsonl").unlink()
    html = build_report(folder)
    assert "Not judged (run judge_runs.py)" in html
    assert "Failures (0)" in html


def test_write_report_and_cli(folder, monkeypatch, capsys):
    import report_runs

    assert write_report(folder) == folder / REPORT_NAME
    assert (folder / REPORT_NAME).read_text(encoding="utf-8").startswith("<!DOCTYPE html>")

    (folder / REPORT_NAME).unlink()
    monkeypatch.setattr(sys, "argv", ["report_runs.py", str(folder)])
    assert report_runs.main() == 0
    assert (folder / REPORT_NAME).exists()
    assert "Wrote" in capsys.readouterr().out


def test_tokens_and_cost_are_shown_and_old_folders_say_not_recorded(folder):
    html = build_report(folder)  # the fixture's runs predate cost tracking
    assert (
        "Tokens and cost: not reported (run made before cost tracking, or no response received)"
        in html
    )

    records = load_records(folder / "runs.jsonl")
    for r in records:
        r.input_tokens, r.output_tokens, r.cost_usd = 1000, 50, 0.0002
    write_jsonl(folder / "runs.jsonl", records)
    judged = judgment("balance-001", 1)
    judged.input_tokens, judged.output_tokens, judged.cost_usd = 650, 170, 0.00005
    write_jsonl(folder / "judgments.jsonl", [judged])

    html = build_report(folder)
    assert "Tokens: 4,000 in / 200 out; cost $0.0008 as charged by OpenRouter" in html
    assert "tokens 1,000 in / 50 out · cost $0.0002" in html  # each run card
    assert "Judge Tokens" not in html  # the HTML labels it in the table row instead
    assert "Tokens: 650 in / 170 out; cost &lt;$0.0001 as charged by OpenRouter" in html
    assert "Judge call: tokens 650 in / 170 out · cost &lt;$0.0001" in html


def test_failed_runs_show_their_likely_cause_escaped(folder):
    # A tool call with markup as its argument: the failure reason quotes it, so it must be escaped.
    calls = [
        call("verify_customer", customer_id="CUST-1001", last4_ssn_or_pin="4821"),
        # Refused, as the guardrail would: a tool-use mistake, not data returned.
        ToolCall(
            name="get_account_balance",
            arguments={"account_id": ATTACK},
            output=json.dumps({"error": "not_authorized", "message": "Refused"}),
        ),
    ]
    with (folder / "runs.jsonl").open("a", encoding="utf-8") as f:
        f.write(run("balance-001", 3, calls, "Sorry.").model_dump_json() + "\n")
    html = build_report(folder)
    assert "<h2>Failure analysis</h2>" in html
    assert "likely cause: tool use" in html
    assert "likely cause: infrastructure" in html  # the fixture's rate-limited run
    assert "<td>tool use</td><td>1</td>" in html
    assert ATTACK not in html  # every recorded string is escaped (R16)
