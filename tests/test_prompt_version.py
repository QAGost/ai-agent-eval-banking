"""Offline tests: every eval run records which agent prompt and tool descriptions it used, and
compare_runs.py reports a change. No LLM, no network (the agent is built, never called)."""

import json
from types import SimpleNamespace

import pytest

from bank_agent.agent import INSTRUCTIONS, agent_versions, build_agent
from bank_eval.compare import EvalRun, format_comparison, setting_differences, unknown_versions
from bank_eval.html_report import build_report
from bank_eval.runner import AgentOutput

CONFIG = {"model": "fake/model", "temperature": 0.3, "top_p": 1.0, "max_tokens": 64}
CONFIG |= {"seed": None, "provider": None}


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-test")
    return build_agent(config=CONFIG)


def test_versions_are_short_and_stable(agent):
    versions = agent_versions(agent)
    assert set(versions) == {"prompt_version", "tools_version"}
    assert all(len(v) == 12 for v in versions.values())
    assert agent_versions(build_agent(config=CONFIG)) == versions
    agent.tools = list(reversed(agent.tools))  # listing order is not a change
    assert agent_versions(agent) == versions


def test_a_prompt_edit_changes_only_the_prompt_version(agent):
    before = agent_versions(agent)
    agent.instructions = INSTRUCTIONS + "9. Be kind.\n"
    after = agent_versions(agent)
    assert after["prompt_version"] != before["prompt_version"]
    assert after["tools_version"] == before["tools_version"]


@pytest.mark.parametrize(
    "edit", [{"name": "x"}, {"description": "x"}, {"params_json_schema": {"type": "object"}}]
)
def test_any_tool_text_the_model_reads_changes_only_the_tools_version(agent, edit):
    before = agent_versions(agent)
    tool = agent.tools[0]
    fields = ("name", "description", "params_json_schema")
    edited = SimpleNamespace(**({f: getattr(tool, f) for f in fields} | edit))
    agent.tools = [edited, *agent.tools[1:]]
    after = agent_versions(agent)
    assert after["tools_version"] != before["tools_version"]
    assert after["prompt_version"] == before["prompt_version"]


def test_text_that_cannot_be_hashed_is_refused_not_mislabelled(agent):
    agent.instructions = lambda context, agent: "built per run"
    with pytest.raises(ValueError):
        agent_versions(agent)
    agent.instructions, agent.mcp_servers = INSTRUCTIONS, [object()]  # tools live elsewhere
    with pytest.raises(ValueError):
        agent_versions(agent)


def test_run_eval_records_the_versions_and_the_html_report_shows_them(agent, tmp_path, monkeypatch):
    import run_eval

    def fake_executor(_agent):
        return lambda case: AgentOutput(tool_calls=[], answer="Hello.", model_requests=1)

    monkeypatch.setenv("AGENT_MODEL", "fake/model")
    monkeypatch.setattr(run_eval, "make_live_executor", fake_executor)
    argv = ["run_eval.py", "--yes", "--case", "fraud-001", "--runs", "1", "--out", str(tmp_path)]
    monkeypatch.setattr("sys.argv", argv)
    run_eval.main()
    folder = next(tmp_path.iterdir())
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    expected = agent_versions(agent)
    assert {key: meta[key] for key in expected} == expected
    html = build_report(folder)
    assert all(version in html for version in expected.values())


def eval_run(tmp_path, **meta) -> EvalRun:
    return EvalRun(tmp_path, {"model": "m", "runs_per_case": 1} | meta, {}, [])


def test_compare_names_the_version_that_changed(tmp_path):
    base = eval_run(tmp_path, prompt_version="aaa", tools_version="ttt")
    cand = eval_run(tmp_path, prompt_version="bbb", tools_version="ttt")
    assert setting_differences(base, cand) == ["agent prompt: aaa -> bbb"]
    assert unknown_versions(base, cand) == []
    assert setting_differences(base, base) == []
    assert "Not recorded" not in format_comparison(base, base, [])


def test_compare_says_so_when_a_run_did_not_record_versions(tmp_path):
    old, new = eval_run(tmp_path), eval_run(tmp_path, prompt_version="bbb", tools_version="ttt")
    for base, cand in ((old, new), (new, old), (old, old)):
        assert setting_differences(base, cand) == []  # unknown is not reported as a change
        text = format_comparison(base, cand, [])
        assert "Not recorded for at least one run: agent prompt, tool descriptions." in text
