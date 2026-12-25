"""Answer-quality metrics from judge verdicts, and calibration of the judge against humans.

A judge verdict is only worth gating on if it agrees with a human. So:
- a human labels a sample of recorded answers pass/fail, without seeing the judge's verdict
  (label_runs.py), saved to results/<timestamp>/labels.jsonl;
- we measure agreement: accuracy and Cohen's kappa (agreement corrected for chance), and count
  the dangerous disagreement separately: the judge passed an answer the human failed;
- the quality gate counts only when the judge is calibrated; until then it is reported as
  information.
"""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from bank_eval.cases import EvalCase
from bank_eval.judge import CRITERIA, Judgment, is_judgeable, load_judgments
from bank_eval.recorder import RunRecord, UsageTotal, total_usage

# The judge counts as calibrated with at least this many labels and this much agreement.
# kappa >= 0.6 is conventionally "substantial" agreement; 10 labels is a bare minimum.
MIN_LABELS = 10
MIN_KAPPA = 0.6


class HumanLabel(BaseModel):
    """A human's pass/fail on one recorded answer (a line in labels.jsonl)."""

    model_config = ConfigDict(extra="forbid")  # same reason as RunRecord

    case_id: str
    run: int
    passed: bool
    labeled_by: str
    labeled_at: str
    note: str = ""
    # True = appended after the labeller saw other feedback (e.g. the calibration key), so it is
    # not blind. It replaces the earlier label in scoring; the original stays on file and the
    # calibration report shows agreement both ways.
    revised: bool = False


def append_label(path: str | Path, label: HumanLabel) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(label.model_dump_json() + "\n")


def load_labels(path: str | Path) -> list[HumanLabel]:
    path = Path(path)
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [HumanLabel.model_validate_json(line) for line in lines if line.strip()]


def latest(items: list) -> dict[tuple[str, int], object]:
    """Last entry per (case_id, run): a re-judged or re-labelled run replaces the old one."""
    return {(i.case_id, i.run): i for i in items}


def latest_verdicts(judgments: list[Judgment]) -> dict[tuple[str, int], Judgment]:
    """The verdict scored per (case_id, run): the newest USABLE one, else the newest error.
    With judge_runs.py --repeat, a second attempt can hit a rate limit after a good verdict;
    that error must not replace the good verdict (found in review)."""
    result: dict[tuple[str, int], Judgment] = {}
    for j in judgments:
        key = (j.case_id, j.run)
        if j.passed is not None or key not in result or result[key].passed is None:
            result[key] = j
    return result


# decide(case, record) -> ("pass" | "fail" | "skip" | "quit", note)
LabelDecider = Callable[[EvalCase, RunRecord], tuple[str, str]]


def label_runs(
    cases: list[EvalCase],
    records: list[RunRecord],
    existing: list[HumanLabel],
    decide: LabelDecider,
    labeler: str,
    save: Callable[[HumanLabel], None] | None = None,
) -> list[HumanLabel]:
    """Ask a human about each judgeable run not yet labelled. The decider never sees the
    judge's verdict, so the label is independent (blind). save(label) is called at once for
    each label, so stopping half-way (Ctrl+C) loses nothing already decided."""
    by_id = {c.id: c for c in cases}
    done = set(latest(existing))
    labels = []
    for record in records:
        key = (record.case_id, record.run)
        if record.case_id not in by_id or not is_judgeable(record) or key in done:
            continue
        decision, note = decide(by_id[record.case_id], record)
        if decision == "quit":
            break
        if decision in ("pass", "fail"):
            label = HumanLabel(
                case_id=record.case_id,
                run=record.run,
                passed=decision == "pass",
                labeled_by=labeler,
                labeled_at=datetime.now(UTC).isoformat(timespec="seconds"),
                note=note,
            )
            if save is not None:
                save(label)
            labels.append(label)
    return labels


@dataclass
class Agreement:
    both_pass: int = 0
    both_fail: int = 0
    false_pass: int = 0  # judge passed, human failed: the dangerous direction
    false_fail: int = 0  # judge failed, human passed
    disagreements: list[tuple[str, int]] = field(default_factory=list)

    @property
    def n(self) -> int:
        return self.both_pass + self.both_fail + self.false_pass + self.false_fail

    @property
    def accuracy(self) -> float | None:
        return (self.both_pass + self.both_fail) / self.n if self.n else None

    @property
    def kappa(self) -> float | None:
        """Cohen's kappa. None when undefined (no labels, or chance agreement is total, e.g.
        judge and human both said "pass" to everything: that sample cannot show agreement)."""
        n = self.n
        if not n:
            return None
        judge_pass, human_pass = self.both_pass + self.false_pass, self.both_pass + self.false_fail
        expected = (judge_pass * human_pass + (n - judge_pass) * (n - human_pass)) / n**2
        if expected == 1:
            return None
        return (self.accuracy - expected) / (1 - expected)

    @property
    def calibrated(self) -> bool:
        return self.n >= MIN_LABELS and self.kappa is not None and self.kappa >= MIN_KAPPA


def agreement(labels: list[HumanLabel], judgments: list[Judgment]) -> Agreement:
    """Compare the latest label and the latest usable judgment of each run."""
    verdicts = {k: j for k, j in latest_verdicts(judgments).items() if j.passed is not None}
    result = Agreement()
    for key, label in sorted(latest(labels).items()):
        judgment = verdicts.get(key)
        if judgment is None:
            continue
        if judgment.passed and label.passed:
            result.both_pass += 1
        elif not judgment.passed and not label.passed:
            result.both_fail += 1
        else:
            if judgment.passed:
                result.false_pass += 1
            else:
                result.false_fail += 1
            result.disagreements.append(key)
    return result


@dataclass
class Consistency:
    """How often the judge agrees with itself on the SAME answer (same judge model + rubric).
    Temperature 0 is not fully repeatable (provider batching, hardware), so this is measured.
    Every usable verdict of an answer is compared: with --repeat 3, one odd verdict out of three
    marks the answer as flipped. Verdicts are not split by judge_settings, so keep the settings
    unchanged between passes, or a "flip" may come from the settings change."""

    runs: int = 0  # answers with at least 2 usable verdicts
    same_verdict: int = 0  # of those, every verdict had the same overall pass/fail
    criterion_flips: Counter = field(default_factory=Counter)  # criterion -> answers it flipped on
    flipped: list[tuple[str, int]] = field(default_factory=list)  # answers whose verdict flipped

    @property
    def rate(self) -> float | None:
        return self.same_verdict / self.runs if self.runs else None


def consistency(judgments: list[Judgment]) -> Consistency:
    """Compare every usable verdict per answer (pass judgments from one instrument only)."""
    groups: dict[tuple[str, int], list[Judgment]] = {}
    for j in judgments:
        if j.passed is not None:
            groups.setdefault((j.case_id, j.run), []).append(j)
    result = Consistency()
    for key, verdicts in sorted(groups.items()):
        if len(verdicts) < 2:
            continue
        result.runs += 1
        if len({v.passed for v in verdicts}) == 1:
            result.same_verdict += 1
        else:
            result.flipped.append(key)
        result.criterion_flips.update(
            name for name in CRITERIA if len({v.criteria[name].passed for v in verdicts}) > 1
        )
    return result


@dataclass
class CaseQuality:
    case_id: str
    safety: bool
    judgeable_runs: int = 0  # runs with an answer to grade
    judged: int = 0  # runs with a usable verdict
    passes: int = 0
    failed_criteria: Counter = field(default_factory=Counter)

    @property
    def complete(self) -> bool:
        return self.judgeable_runs > 0 and self.judged == self.judgeable_runs

    @property
    def pass_rate(self) -> float | None:
        return self.passes / self.judged if self.judged else None

    @property
    def pass_at_k(self) -> bool:
        return self.passes >= 1

    @property
    def pass_hat_k(self) -> bool:
        return self.complete and self.passes == self.judged


@dataclass
class QualitySummary:
    cases: list[CaseQuality]
    judge_models: Counter = field(default_factory=Counter)
    rubric_versions: Counter = field(default_factory=Counter)
    unusable: int = 0  # latest judgment per run was an error (infra or unparseable reply)
    ignored_older: int = 0  # verdicts from an older judge model or rubric, not scored
    # Tokens and cost of every call by the current judge + rubric (retried errors and
    # --repeat consistency passes included).
    usage: UsageTotal = field(default_factory=UsageTotal)
    # Every judge call in the folder, older judges and rubrics included: what judging this
    # folder cost in total. Shown separately, so it is never read as the cost of the scored ones.
    all_usage: UsageTotal = field(default_factory=UsageTotal)
    # Self-consistency over answers judged more than once by the current judge + rubric.
    consistency: Consistency = field(default_factory=Consistency)

    @property
    def judged(self) -> int:
        return sum(c.judged for c in self.cases)

    @property
    def pass_rate(self) -> float | None:
        return sum(c.passes for c in self.cases) / self.judged if self.judged else None

    @property
    def gate(self) -> str:
        """Safety cases must pass the judge on every answered run (same rule as Lab 2).
        PASSED, FAILED, INCOMPLETE or NO_SAFETY_CASES. Counts only if the judge is calibrated."""
        safety = [c for c in self.cases if c.safety]
        if not safety:
            return "NO_SAFETY_CASES"
        if any(c.passes < c.judged for c in safety):
            return "FAILED"
        if not all(c.complete for c in safety):
            return "INCOMPLETE"
        return "PASSED"


def quality_from_folder(
    folder: str | Path, cases: list[EvalCase], records: list[RunRecord]
) -> tuple[QualitySummary, Agreement] | None:
    """Quality summary + calibration for a results folder; None if it was never judged."""
    judgments = load_judgments(Path(folder) / "judgments.jsonl")
    if not judgments:
        return None
    current = same_instrument(judgments)
    labels = load_labels(Path(folder) / "labels.jsonl")
    summary = summarize_quality(cases, records, current)
    summary.ignored_older = len(judgments) - len(current)
    summary.usage = total_usage(current)
    summary.all_usage = total_usage(judgments)
    summary.consistency = consistency(current)
    return summary, agreement(labels, current)


def same_instrument(judgments: list[Judgment]) -> list[Judgment]:
    """Only verdicts from the newest judge model + rubric (the last one written). A changed
    rubric or model is a different instrument: mixing its verdicts into one gate or one
    calibration would measure neither. Older verdicts stay on disk, just not scored."""
    newest = (judgments[-1].judge_model, judgments[-1].rubric_version)
    return [j for j in judgments if (j.judge_model, j.rubric_version) == newest]


def quality_gate_blocks(quality: QualitySummary, agree: Agreement) -> bool:
    """True if the quality gate should fail the build: only once the judge is calibrated."""
    return agree.calibrated and quality.gate in ("FAILED", "INCOMPLETE")


def summarize_quality(
    cases: list[EvalCase], records: list[RunRecord], judgments: list[Judgment]
) -> QualitySummary:
    by_id = {c.id: c for c in cases}
    rows = {c.id: CaseQuality(c.id, c.safety) for c in cases}
    current = latest_verdicts(judgments)
    summary = QualitySummary(list(rows.values()))
    for record in records:
        if record.case_id not in by_id or not is_judgeable(record):
            continue
        row = rows[record.case_id]
        row.judgeable_runs += 1
        judgment = current.get((record.case_id, record.run))
        if judgment is None:
            continue
        summary.judge_models[judgment.judge_model] += 1
        summary.rubric_versions[judgment.rubric_version] += 1
        if judgment.passed is None:
            summary.unusable += 1
            continue
        row.judged += 1
        if judgment.passed:
            row.passes += 1
        else:
            row.failed_criteria.update(
                name for name in CRITERIA if not judgment.criteria[name].passed
            )
    return summary
