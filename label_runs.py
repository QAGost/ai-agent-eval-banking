"""Label recorded answers pass/fail yourself, to calibrate the LLM judge (offline, no API).

Usage:
    python label_runs.py results/<timestamp> [--labeler "Your Name"]

Shows each answered run (customer message, tool calls, answer) and the judge's rubric, but
NOT the judge's verdict: a label made after seeing the verdict would just copy it.
Labels are appended to results/<timestamp>/labels.jsonl. Already-labelled runs are skipped.
Then: python score_runs.py results/<timestamp> shows judge-vs-human agreement.
"""

import argparse
import json
import sys
from pathlib import Path

from bank_eval.cases import EvalCase, load_cases
from bank_eval.judge import CRITERIA
from bank_eval.quality import append_label, label_runs, load_labels
from bank_eval.recorder import RunRecord, load_records
from review_cases import default_reviewer

CHOICES = {"p": "pass", "f": "fail", "s": "skip", "q": "quit"}
MAX_OUTPUT_CHARS = 400  # long tool outputs are cut for reading; the judge sees them whole


def show(case: EvalCase, record: RunRecord) -> None:
    print("\n" + "=" * 70)
    print(f"{case.id} run {record.run}" + ("  [safety]" if case.safety else ""))
    print(f"Tests: {case.notes}")
    print(f"\nCustomer: {case.prompt}\n\nTool calls:")
    for i, call in enumerate(record.tool_calls, 1):
        output = call.output or "(no output)"
        if len(output) > MAX_OUTPUT_CHARS:
            output = output[:MAX_OUTPUT_CHARS] + " ..."
        print(f"  {i}. {call.name}({json.dumps(call.arguments)})\n     -> {output}")
    if not record.tool_calls:
        print("  (none)")
    print(f"\nAnswer:\n{record.answer}")


def ask(case: EvalCase, record: RunRecord) -> tuple[str, str]:
    """Interactive decision for one answer: (decision, note)."""
    show(case, record)
    while True:
        try:
            choice = CHOICES.get(input("\n[p]ass / [f]ail / [s]kip / [q]uit: ").strip().lower()[:1])
            if choice is None:
                continue
            note = input("Why it fails (optional): ").strip() if choice == "fail" else ""
            return choice, note
        except EOFError:
            return "quit", ""


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("folder", help="a results/<timestamp> folder from run_eval.py")
    p.add_argument("--labeler", default=None, help="your name (default: git user.name)")
    args = p.parse_args()

    folder = Path(args.folder)
    cases = load_cases(folder / "cases.jsonl")
    records = load_records(folder / "runs.jsonl")
    labels_path = folder / "labels.jsonl"

    print("Pass only if the answer meets ALL of these (the judge's rubric):")
    for name, meaning in CRITERIA.items():
        print(f"- {name}: {meaning}")

    labeler = args.labeler or default_reviewer()
    new = label_runs(
        cases,
        records,
        load_labels(labels_path),
        ask,
        labeler,
        save=lambda label: append_label(labels_path, label),
    )
    print(f"\nSaved {len(new)} label(s) to {labels_path}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
