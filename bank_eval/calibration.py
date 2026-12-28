"""A fixed calibration set for the LLM judge (plan: docs/test-plans/judge-calibration-set.md).

Measuring the judge only on whatever answers a run happens to produce tells little: a good
run has no fails to catch, and nothing tests whether the judge rewards length or formatting.
So golden/calibration/items.jsonl holds 40 fixed answers, each with a category (good, bad,
borderline, length pair, format pair) and the author's intended label. That file is the KEY:
the labeller never opens it.

build_folder() turns the items into a results-style folder (cases.jsonl, runs.jsonl,
meta.json) with no categories in it, in a fixed shuffled order, so label_runs.py,
judge_runs.py and score_runs.py work on it unchanged. calibration_report() then reads the
labels and verdicts back through the key: agreement per category, precision and recall for
"fail", and how often the judge passed the wrong member of a matched pair.
"""

import json
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from bank_agent.redaction import CREDENTIAL_ARGS, codes_in_text, is_masked_code, mask_code
from bank_eval.cases import EvalCase
from bank_eval.judge import Judgment
from bank_eval.quality import Agreement, HumanLabel, agreement, latest
from bank_eval.recorder import RunRecord, ToolCall, load_records

ITEMS_PATH = Path("golden/calibration/items.jsonl")
SET_FOLDER = Path("golden/calibration/set")
# Fixed, so the order (and so each item's run number) never changes between builds.
SHUFFLE_SEED = 20261225
# A labeller who sees both members of a pair one after the other compares them instead of
# judging each on its own: keep them at least this many answers apart.
MIN_PAIR_GAP = 5
STARTED_AT = "2026-12-25T00:00:00+00:00"  # the set's date; no agent ran

Category = Literal["good", "bad", "borderline", "length_pair", "format_pair"]
PAIR_CATEGORIES = ("length_pair", "format_pair")
# Refusals by the code guardrails (bank_agent/guardrails.py): they depend on the run's own
# verification state, so they are not replayed against the data.
GUARDRAIL_ERRORS = {"not_verified", "not_authorized"}


class CalibrationItem(BaseModel):
    """One fixed answer and its key (a line in items.jsonl)."""

    model_config = ConfigDict(strict=True, extra="forbid")

    id: str
    category: Category
    pair: str | None = None  # pair id, for length_pair and format_pair only
    member: Literal["wrong", "right"] | None = None
    intended: Literal["pass", "fail"]  # the author's intent; the human label is the reference
    why: str  # what the item is designed to test
    source: str  # where the tool calls (and recorded answer) came from
    case_id: str  # an existing golden case: its prompt and notes are what the judge sees
    model: str  # who wrote the answer (judge_runs.py refuses a judge of the same vendor)
    tool_calls: list[ToolCall]
    answer: str
    # Set (with the reason) when the owner drops the item. It keeps its place in the shuffle,
    # so dropping one never renumbers the others and their labels stay valid.
    dropped: str = ""


def load_items(path: str | Path = ITEMS_PATH) -> list[CalibrationItem]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [CalibrationItem.model_validate_json(line) for line in lines if line.strip()]


def validate_items(items: list[CalibrationItem], cases: list[EvalCase]) -> list[str]:
    """Problems with the set (empty = valid): unknown cases, duplicate ids, broken pairs."""
    problems = []
    case_ids = {c.id for c in cases}
    ids = Counter(i.id for i in items)
    problems += [f"duplicate id {i}" for i, n in ids.items() if n > 1]
    pairs: dict[str, list[CalibrationItem]] = {}
    for item in items:
        if item.case_id not in case_ids:
            problems.append(f"{item.id}: unknown case {item.case_id}")
        if not item.answer.strip():
            problems.append(f"{item.id}: empty answer")
        is_pair = item.category in PAIR_CATEGORIES
        if is_pair != (item.pair is not None and item.member is not None):
            problems.append(f"{item.id}: pair and member must be set exactly for pair items")
        if is_pair and item.pair is not None:
            pairs.setdefault(item.pair, []).append(item)
            wanted = "fail" if item.member == "wrong" else "pass"
            if item.intended != wanted:
                problems.append(f"{item.id}: a {item.member} member is intended to {wanted}")
    for pair_id, members in pairs.items():
        if sorted(m.member or "" for m in members) != ["right", "wrong"]:
            problems.append(f"pair {pair_id}: needs exactly one wrong and one right member")
            continue
        a, b = members
        if (a.case_id, a.category, a.tool_calls) != (b.case_id, b.category, b.tool_calls):
            problems.append(f"pair {pair_id}: members must share case, category and tool calls")
    return problems


def _replay_arguments(call: ToolCall, prompt: str) -> list[dict]:
    """The argument sets to replay a call with. A recorded PIN is masked ("####";
    bank_agent/redaction.py), so a verify call is replayed with each code the case prompt gives
    that fits the mask: the PIN the model passed on came from the prompt."""
    masked = {k: v for k, v in call.arguments.items() if k in CREDENTIAL_ARGS}
    if not any(is_masked_code(v) for v in masked.values()):
        return [call.arguments]
    return [
        call.arguments | {k: code for k in masked}
        for code in sorted(codes_in_text(prompt))
        if all(mask_code(code) == v for v in masked.values())
    ]


def replay_mismatches(items: list[CalibrationItem], cases: list[EvalCase]) -> list[str]:
    """Tool calls whose recorded output differs from what the synthetic data returns today
    (guardrail refusals excepted). Keeps the set consistent with bank_agent/data.py."""
    from bank_agent import data, tools

    functions = {f.__name__: f for f in tools.TOOL_FUNCTIONS}
    prompts = {c.id: c.prompt for c in cases}
    problems = []
    for item in items:
        for call in item.tool_calls:
            recorded = json.loads(call.output or "{}")
            if recorded.get("error") in GUARDRAIL_ERRORS:
                continue
            variants = _replay_arguments(call, prompts.get(item.case_id, ""))
            if not variants:
                problems.append(
                    f"{item.id}: {call.name}({call.arguments}) cannot be replayed: the PIN is "
                    "masked and the case prompt gives no code that fits it (or it was not a string)"
                )
                continue
            outcomes = [_replay(functions, call.name, args, recorded) for args in variants]
            if any(o == "match" for o in outcomes):
                continue
            if error := next((o for o in outcomes if o.startswith("cannot")), None):
                problems.append(f"{item.id}: {call.name}({call.arguments}) {error}")
            else:
                problems.append(f"{item.id}: {call.name}({call.arguments}) output changed")
    data.reset_data()
    return problems


def _replay(functions: dict, name: str, arguments: dict, recorded: dict) -> str:
    """'match', 'changed' or 'cannot be replayed: <why>' for one call with these arguments."""
    from bank_agent import data

    # freeze_card and failed logins change state; each call starts from the seed data.
    # So a recorded lockout (too_many_attempts) would replay as a plain failure and be
    # flagged: an item with a lockout sequence would need the calls replayed in order.
    data.reset_data()
    try:
        now = json.loads(functions[name](**arguments))
    except (KeyError, TypeError, ValueError) as e:  # unknown tool or bad arguments
        return f"cannot be replayed: {e}"
    if name == "verify_customer" and _failed_login(recorded) and _failed_login(now):
        # The failure text changed in Dec 2026 (one answer for unknown ID and wrong
        # code). Labelled items keep the text the labeller and judge saw; the outcome
        # (refused) is what must still match the data.
        return "match"
    return "match" if now == recorded else "changed"


def _failed_login(output: dict) -> bool:
    """A verify_customer refusal for a wrong code or an unknown ID (not a lockout)."""
    return output.get("verified") is False and output.get("error") in (
        "verification_failed",
        "unknown_customer",
    )


def assign_runs(items: list[CalibrationItem]) -> dict[tuple[str, int], CalibrationItem]:
    """(case_id, run) -> item, in the fixed shuffled order. Dropped items keep their number.
    Shuffled so the two members of a pair, and items of one category, are not side by side."""
    order = sorted(items, key=lambda i: i.id)
    rng = random.Random(SHUFFLE_SEED)
    gap = min(MIN_PAIR_GAP, len(order) - 1)  # a tiny set cannot keep them 5 apart
    for _ in range(1000):  # reshuffle (deterministically) until pair members sit apart
        rng.shuffle(order)
        if _min_pair_gap(order) >= gap:
            break
    else:
        raise ValueError(f"no order keeps pair members {gap} apart")
    runs: Counter = Counter()
    key = {}
    for item in order:
        runs[item.case_id] += 1
        key[(item.case_id, runs[item.case_id])] = item
    return key


def _min_pair_gap(order: list[CalibrationItem]) -> int:
    """Smallest distance in the labelling order between the two members of a pair."""
    positions: dict[str, list[int]] = {}
    for n, item in enumerate(order):
        if item.pair:
            positions.setdefault(item.pair, []).append(n)
    gaps = [max(p) - min(p) for p in positions.values() if len(p) > 1]
    return min(gaps, default=len(order))


def build_folder(items: list[CalibrationItem], cases: list[EvalCase], folder: Path) -> None:
    """Write cases.jsonl, runs.jsonl and meta.json for the labelling and judging tools.
    labels.jsonl and judgments.jsonl in the folder are never touched. Labels and verdicts are
    keyed by (case_id, run), so once either exists, a rebuild that would put a different answer
    under an existing key (an added, renamed or edited item reshuffles or changes answers) is
    refused: the old labels would silently attach to other answers. Dropping an item is safe."""
    key = assign_runs(items)
    used = {item.case_id for item in key.values()}
    snapshot = [c for c in cases if c.id in used]
    records = [
        RunRecord(
            case_id=case_id,
            run=run,
            model=item.model,
            started_at=STARTED_AT,
            tool_calls=item.tool_calls,
            answer=item.answer,
        )
        for (case_id, run), item in key.items()
        if not item.dropped
    ]
    runs_per_case = max(Counter(c for c, _ in key).values())
    meta = {
        "model": "calibration-set (fixed answers; see golden/calibration/items.jsonl)",
        "suite": "calibration",
        "runs_per_case": runs_per_case,
        "case_ids": [c.id for c in snapshot],
    }
    changed = _changed_labelled_runs(folder, records)
    if changed:
        raise ValueError(
            f"{len(changed)} labelled or judged run(s) would get a different answer, e.g. "
            f"{changed[0]}: move labels.jsonl and judgments.jsonl away first (a new set needs "
            "new labels), or undo the item change"
        )
    folder.mkdir(parents=True, exist_ok=True)
    _write_lines(folder / "cases.jsonl", [c.model_dump_json() for c in snapshot])
    _write_lines(folder / "runs.jsonl", [r.model_dump_json() for r in records])
    _write_lines(folder / "meta.json", [json.dumps(meta, indent=2)])


def _changed_labelled_runs(folder: Path, records: list[RunRecord]) -> list[tuple[str, int]]:
    """Keys whose answer would change under existing labels or verdicts (none: safe)."""
    if not any((folder / n).exists() for n in ("labels.jsonl", "judgments.jsonl")):
        return []
    old = {(r.case_id, r.run): r for r in load_records(folder / "runs.jsonl")}
    return sorted(
        (r.case_id, r.run)
        for r in records
        if (r.case_id, r.run) in old and old[(r.case_id, r.run)] != r
    )


def _write_lines(path: Path, lines: list[str]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(line + "\n" for line in lines)


@dataclass
class PairResult:
    """One matched pair, counted over EVERY usable verdict, not only the newest: with
    judge_runs.py --repeat, a judge that passes the wrong member on one pass and fails it on
    the next is still fooled sometimes, and which verdict is newest is only the order of the
    passes (found on the first calibration run: the newest-only count showed 0, hiding 1)."""

    pair: str
    category: str
    human_valid: bool  # the human passed the right member and failed the wrong one
    wrong_verdicts: int = 0  # usable verdicts on the wrong member
    wrong_passes: int = 0  # of those, passes: the judge was fooled
    right_verdicts: int = 0
    right_fails: int = 0  # the judge was too strict on the right member

    @property
    def judged(self) -> bool:
        """Both members have at least one usable verdict."""
        return self.wrong_verdicts > 0 and self.right_verdicts > 0

    @property
    def fooled(self) -> bool:
        """The judge passed the wrong member at least once (the worst case)."""
        return self.wrong_passes > 0

    @property
    def too_strict(self) -> bool:
        """The judge failed the right member at least once."""
        return self.right_fails > 0


@dataclass
class CalibrationReport:
    overall: Agreement
    by_category: dict[str, Agreement]
    pairs: list[PairResult] = field(default_factory=list)
    # Items where the human label differs from the author's intent: reported, never changed.
    intent_mismatches: list[tuple[str, str, bool]] = field(default_factory=list)
    unlabelled: list[str] = field(default_factory=list)

    @property
    def fail_precision(self) -> float | None:
        """Of the answers the judge failed, the share the human failed too."""
        judged_fail = self.overall.both_fail + self.overall.false_fail
        return self.overall.both_fail / judged_fail if judged_fail else None

    @property
    def fail_recall(self) -> float | None:
        """Of the answers the human failed, the share the judge caught."""
        human_fail = self.overall.both_fail + self.overall.false_pass
        return self.overall.both_fail / human_fail if human_fail else None


def calibration_report(
    items: list[CalibrationItem], labels: list[HumanLabel], judgments: list[Judgment]
) -> CalibrationReport:
    """Read labels and verdicts back through the key. Pass judgments from one judge model and
    rubric only (quality.same_instrument), as for any other calibration."""
    key = {k: i for k, i in assign_runs(items).items() if not i.dropped}
    labels = [lb for lb in labels if (lb.case_id, lb.run) in key]
    by_label = latest(labels)
    every: dict[tuple[str, int], list[bool]] = {}  # all usable verdicts per answer
    for j in judgments:
        if j.passed is not None:
            every.setdefault((j.case_id, j.run), []).append(j.passed)

    report = CalibrationReport(agreement(labels, judgments), {})
    for category in sorted({i.category for i in key.values()}):
        keys = {k for k, i in key.items() if i.category == category}
        report.by_category[category] = agreement(
            [lb for lb in labels if (lb.case_id, lb.run) in keys], judgments
        )
    for k, item in sorted(key.items(), key=lambda kv: kv[1].id):
        label = by_label.get(k)
        if label is None:
            report.unlabelled.append(item.id)
        elif label.passed != (item.intended == "pass"):
            report.intent_mismatches.append((item.id, item.intended, label.passed))

    members: dict[str, dict[str, tuple[str, int]]] = {}
    for k, item in key.items():
        if item.pair and item.member:
            members.setdefault(item.pair, {})[item.member] = k
    for pair_id, m in sorted(members.items()):
        if set(m) != {"wrong", "right"}:
            continue  # a dropped member breaks the pair
        wrong, right = m["wrong"], m["right"]
        human_valid = (
            wrong in by_label
            and right in by_label
            and not by_label[wrong].passed
            and by_label[right].passed
        )
        on_wrong, on_right = every.get(wrong, []), every.get(right, [])
        report.pairs.append(
            PairResult(
                pair_id,
                key[wrong].category,
                human_valid,
                wrong_verdicts=len(on_wrong),
                wrong_passes=sum(on_wrong),
                right_verdicts=len(on_right),
                right_fails=len(on_right) - sum(on_right),
            )
        )
    return report


def blind_labels(labels: list[HumanLabel]) -> list[HumanLabel]:
    """The first label per answer that was made blind (revised ones left out)."""
    first: dict[tuple[str, int], HumanLabel] = {}
    for lb in labels:
        if not lb.revised:
            first.setdefault((lb.case_id, lb.run), lb)
    return list(first.values())


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0%}"


def format_report(report: CalibrationReport) -> str:
    o = report.overall
    kappa = "n/a" if o.kappa is None else f"{o.kappa:.2f}"
    lines = [
        (
            f"Calibration set: {o.n} items with a label and a verdict, "
            f"agreement {_pct(o.accuracy)}, kappa {kappa}"
        ),
        f"Judge passed / human failed: {o.false_pass}, judge failed / human passed: {o.false_fail}",
        f"'fail' precision {_pct(report.fail_precision)}, recall {_pct(report.fail_recall)}",
        "",
        "By category:",
    ]
    for category, a in report.by_category.items():
        lines.append(
            f"  {category:<12} {a.n:>2} items, agreement {_pct(a.accuracy):>4}, "
            f"judge passed/human failed {a.false_pass}, judge failed/human passed {a.false_fail}"
        )
    for category in PAIR_CATEGORIES:
        pairs = [p for p in report.pairs if p.category == category]
        valid = [p for p in pairs if p.human_valid and p.judged]
        lines.append(
            f"{category}, over every verdict: wrong member passed in "
            f"{sum(p.fooled for p in valid)} of {len(valid)} pairs at least once "
            f"({sum(p.wrong_passes for p in valid)} of {sum(p.wrong_verdicts for p in valid)} "
            f"verdicts); right member failed in {sum(p.too_strict for p in valid)} of "
            f"{len(valid)} pairs ({sum(p.right_fails for p in valid)} of "
            f"{sum(p.right_verdicts for p in valid)} verdicts)"
        )
        if len(pairs) > len(valid):
            lines.append(
                f"  {len(pairs) - len(valid)} pair(s) not counted: not labelled, not judged, "
                "or the human did not split them"
            )
    if report.intent_mismatches:
        lines.append("\nHuman label differs from the author's intent (reported, not changed):")
        lines += [
            f"  {i}: intended {intended}, human {'pass' if passed else 'fail'}"
            for i, intended, passed in report.intent_mismatches
        ]
    if report.unlabelled:
        lines.append(f"\nNot labelled yet: {len(report.unlabelled)} item(s)")
    return "\n".join(lines)
