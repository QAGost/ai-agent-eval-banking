"""Print the step-level trace of saved runs (offline, no API calls).

Usage:
    python trace_runs.py results/<timestamp> <case_id>            # every run of the case
    python trace_runs.py results/<timestamp> <case_id> --run 3    # one run
    python trace_runs.py results/<timestamp> <case_id> --full     # long text not shortened

Each run prints as a tree: the agent, each turn, each model call (tokens, what the model said
or asked for) and each tool call (arguments, result), with durations. Tool calls are numbered
as in the checks and failure analysis ("tool call #2 get_account_balance"). Credentials are
already redacted in the file. The same trace is in Jaeger when the run was made with
OTEL_EXPORTER_OTLP_ENDPOINT set: search for the trace ID printed here.
"""

import argparse
import sys
from pathlib import Path

from bank_agent.tracing import CREDENTIAL_ARGS, Redactor
from bank_eval.recorder import load_records
from bank_eval.trace_view import format_trace, load_spans, spans_for


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], formatter_class=argparse.RawTextHelpFormatter
    )
    p.add_argument("folder", help="results/<timestamp> folder from run_eval.py")
    p.add_argument("case_id", help="the case to show")
    p.add_argument("--run", type=int, help="one run number (default: every run of the case)")
    p.add_argument("--full", action="store_true", help="do not shorten long text")
    args = p.parse_args()

    folder = Path(args.folder)
    records = [
        r
        for r in load_records(folder / "runs.jsonl")
        if r.case_id == args.case_id and (args.run is None or r.run == args.run)
    ]
    if not records:
        print(
            f"No run of {args.case_id}"
            + (f" with run {args.run}" if args.run else "")
            + f" in {folder}"
        )
        return 1
    traces_path = folder / "traces.jsonl"
    spans = load_spans(traces_path) if traces_path.exists() else []

    for record in records:
        # The error text comes from runs.jsonl, which is not redacted: an SDK error can quote raw
        # tool arguments, the PIN included (found in review).
        redact = Redactor(
            {
                str(call.arguments[k])
                for call in record.tool_calls
                for k in CREDENTIAL_ARGS
                if call.arguments.get(k) is not None
            }
        )
        error = redact.text(record.error) if record.error else None
        outcome = f"ERROR {record.error_type}: {error}" if error else "finished"
        print(f"\n{record.case_id} run {record.run} ({outcome}, {record.latency_s:.1f}s)")
        if record.trace_id is None:
            print("  no trace: tracing was off, or the run was made before traces were recorded")
            continue
        print(f"  trace {record.trace_id}")
        # Approval decisions live in the run record, not in the trace: a rejected write shows
        # in the trace only as a tool call with no result.
        for d in record.approvals or []:
            verdict = "approved" if d.approved else "rejected"
            print(f"  approval: {d.tool}({d.arguments}) {verdict} by {d.decided_by}")
        found = spans_for(spans, record.trace_id)
        if not found:
            print(f"  trace not found in {traces_path}")
            continue
        for line in format_trace(found, full=args.full):
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
