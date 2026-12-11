"""Offline guards on the GitHub workflows: the live-eval workflow stays locked down.

Plain-text checks (no YAML library is pinned). They exist so that a later edit cannot
quietly let a pull request or a stranger spend API requests or read OPENROUTER_API_KEY.
"""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"


def code(path: Path) -> str:
    """The workflow text without comment lines (comments may mention events and secrets)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#")) + "\n"


LIVE = code(WORKFLOWS / "live-eval.yml")


def triggers(text: str) -> set[str]:
    """Event names under the top-level `on:` key."""
    block = re.search(r"^on:\n((?:[ \t]+.*\n|\n)+)", text, re.MULTILINE)
    assert block, "no top-level on: block"
    return set(re.findall(r"^  ([a-z_]+):", block.group(1), re.MULTILINE))


def test_live_eval_starts_only_by_hand():
    assert triggers(LIVE) == {"workflow_dispatch"}
    # Stated outright too, so a trigger added in another shape (e.g. `on: [push]`) fails.
    header = LIVE.split("jobs:")[0]
    for event in ("pull_request", "push", "schedule", "workflow_run", "issue_comment"):
        assert event not in header, event


def test_live_eval_is_owner_only_and_needs_approval():
    # On a re-run `actor` stays the original user, so the person who clicked is checked too.
    assert "github.actor == github.repository_owner" in LIVE
    assert "github.triggering_actor == github.repository_owner" in LIVE
    assert re.search(r"^    environment: live-eval$", LIVE, re.MULTILINE)


def test_live_eval_has_a_read_only_token_a_timeout_and_one_run_at_a_time():
    permissions = re.search(r"^permissions:\n((?:  .*\n)+)", LIVE, re.MULTILINE).group(1)
    assert permissions.strip() == "contents: read"
    assert re.search(r"timeout-minutes: \d+", LIVE)
    assert "cancel-in-progress: false" in LIVE and "group: live-eval" in LIVE


def test_the_api_key_is_only_given_to_the_steps_that_call_the_api():
    # Never at workflow or job level: only on the eval and judge steps.
    assert LIVE.count("secrets.OPENROUTER_API_KEY") == 2
    assert "OPENROUTER_API_KEY" not in LIVE.split("    steps:")[0]


def test_inputs_never_go_straight_into_a_shell_script():
    # Expressions like ${{ inputs.x }} must reach shell code through env vars, never inline.
    scripts = re.findall(r"run: \|\n((?:          .*\n)+)", LIVE)
    scripts += re.findall(r"run: (?!\|)(.+)", LIVE)
    assert scripts
    for script in scripts:
        assert "${{" not in script, script


def test_only_live_eval_can_see_the_api_key():
    for path in WORKFLOWS.glob("*.yml"):
        if path.name != "live-eval.yml":
            assert "OPENROUTER_API_KEY" not in code(path), path.name


def test_every_action_is_pinned_to_a_full_commit_sha():
    for path in WORKFLOWS.glob("*.yml"):
        for use in re.findall(r"^\s*(?:- )?uses: (\S+)", code(path), re.MULTILINE):
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", use), f"{path.name}: {use}"


def test_a_cancelled_run_stops_spending():
    # always() would still start the (paid) judge after the owner pressed Cancel.
    assert "always()" not in LIVE
    assert LIVE.count("!cancelled()") >= 3


def test_secrets_are_never_passed_wholesale():
    assert "secrets: inherit" not in LIVE
    assert "toJSON(secrets)" not in LIVE and "toJson(secrets)" not in LIVE


def test_the_script_scan_really_scans_every_run_block():
    # Guards the guard: if a run: block takes a shape the regex misses, this fails.
    block = re.compile(r"run: \|\n((?:          .*\n)+)")
    single = re.compile(r"run: (?!\|)(.+)")
    found = len(block.findall(LIVE)) + len(single.findall(LIVE))
    assert found == len(re.findall(r"^\s+run: ", LIVE, re.MULTILINE))


def input_block(name: str) -> list[str]:
    """The stripped lines under one workflow_dispatch input (indented deeper than its name).

    Line-based on purpose: no backtracking regex (CodeQL py/redos).
    """
    lines = LIVE.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == f"{name}:"), None)
    assert start is not None, f"no input named {name!r}"
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = []
    for line in lines[start + 1 :]:
        if len(line) - len(line.lstrip()) <= indent:
            break
        block.append(line.strip())
    return block


def choices(name: str) -> list[str]:
    """The options of a choice input, written as a "- value" list."""
    block = input_block(name)
    assert "type: choice" in block, name
    return [line[2:] for line in block if line.startswith("- ")]


def test_live_eval_offers_smoke_and_full_and_checks_the_suite_input():
    # Smoke is the default (cheapest); the suite reaches the script only through an env var
    # and is checked against the two allowed values before anything runs.
    block = input_block("suite")
    assert "default: smoke" in block
    assert "options: [smoke, full]" in block
    assert "SUITE: ${{ inputs.suite }}" in LIVE
    assert "suite_re='^(smoke|full)$'" in LIVE
    assert '--suite "$SUITE"' in LIVE


def test_the_default_agent_model_is_the_paid_baseline_model():
    # The free variant is often rate-limited (429) for everyone, and the stored Gemma baseline
    # ran on the paid one, so the one-click default must be the paid model.
    assert "default: google/gemma-4-31b-it" in input_block("agent_model")
    assert choices("agent_model")[0] == "google/gemma-4-31b-it"
    assert "default: deepseek/deepseek-v4.1-flash-1017" in input_block("judge_model")


def test_the_listed_models_follow_the_repo_rules():
    from bank_eval.judge import DEFAULT_JUDGE_MODEL

    agents, judges = choices("agent_model"), choices("judge_model")
    assert DEFAULT_JUDGE_MODEL in judges
    for model in agents + judges:
        assert not model.startswith("openrouter/"), model  # a router has no single model
        assert re.fullmatch(r"[A-Za-z0-9._:/-]+", model), model  # passes the input check
    # Any listed judge with any listed agent: never the same vendor (judge_runs.py refuses it).
    vendors = {m.split("/")[0] for m in agents}
    assert all(j.split("/")[0] not in vendors for j in judges)


def test_a_typed_model_overrides_the_list_and_is_checked():
    for kind in ("agent", "judge"):
        custom = input_block(f"{kind}_model_custom")
        assert "type: string" in custom and 'default: ""' in custom
        upper = kind.upper()
        assert f'{kind}="${{{upper}_MODEL_CUSTOM:-${upper}_MODEL_PICKED}}"' in LIVE
        assert f'[[ "${kind}" =~ $models_re && -n "${kind}" ]]' in LIVE


def test_the_model_check_refuses_newlines_routers_and_a_same_vendor_judge():
    # models_re has no newline in its class, so an API dispatch cannot smuggle an extra
    # GITHUB_OUTPUT line; routers and a same-vendor judge fail before any paid request.
    assert "models_re='^[A-Za-z0-9._:/-]*$'" in LIVE
    assert '[[ "$m" != openrouter/* ]]' in LIVE
    assert 'for m in "$agent" "$judge"; do' in LIVE
    assert 'if [[ "$JUDGE" == "true" && "${agent%%/*}" == "${judge%%/*}" ]]; then' in LIVE
    assert "JUDGE: ${{ inputs.judge }}" in LIVE


def test_the_model_reaches_the_api_steps_only_after_the_check():
    # The eval and judge steps read the checked value, never the raw inputs.
    assert "AGENT_MODEL: ${{ steps.inputs.outputs.agent_model }}" in LIVE
    assert "JUDGE_MODEL: ${{ steps.inputs.outputs.judge_model }}" in LIVE
    for raw in ("inputs.agent_model", "inputs.judge_model"):
        assert LIVE.count(raw + " }}") == 1, raw  # only the job-level env var
        assert LIVE.count(raw + "_custom }}") == 1, raw
