"""Run the banking agent once from the command line.

Usage:
    python run_agent.py 'Is the $1,240 charge on my account suspicious?'
    python run_agent.py --mcp 'Is the $1,240 charge on my account suspicious?'

Use single quotes: in bash and PowerShell, "$1" inside double quotes is expanded.

--mcp: the agent gets its tools from the mock bank MCP server (bank_mcp/server.py, started as
a subprocess) instead of calling the Python functions directly. Same tools, same data.

A write tool (freeze_card) does not run until you approve it at the prompt; anything but "y"
is a no (bank_agent/approvals.py).

Prints the final answer, every tool call (name + arguments) the agent made, every approval
decision, the run latency, the number of model requests used and which model served them.
"""

import asyncio
import sys
import time

from agents import ToolCallItem

from bank_agent.agent import RUN_CONFIG, ServedModelLog, bank_mcp_server, build_agent
from bank_agent.approvals import ApprovalDecision, run_with_approvals
from bank_agent.guardrails import conversation
from bank_eval.report import format_cost

MAX_TURNS = 8


def ask_human(tool: str, arguments: dict) -> tuple[bool, str]:
    """The approver: the person running this script decides. Default (just Enter) is no."""
    try:
        answer = input(f"\nApprove {tool}({arguments})? [y/N] ")
    except EOFError:  # no keyboard (piped or closed input): nobody can approve, so it is a no
        return False, "nobody (run_agent.py: no input)"
    return answer.strip().lower() == "y", "human (run_agent.py)"


def print_decisions(decisions: list[ApprovalDecision]) -> None:
    print("\n=== Approvals ===")
    if not decisions:
        print("(none asked)")
    for d in decisions:
        verdict = "approved" if d.approved else "rejected"
        print(f"{d.tool}({d.arguments}): {verdict} by {d.decided_by} at {d.decided_at}")


async def run(
    question: str, use_mcp: bool, served: ServedModelLog, decisions: list[ApprovalDecision]
):
    options = {
        "max_turns": MAX_TURNS,
        "run_config": RUN_CONFIG,
        "approver": ask_human,
        "decisions": decisions,
    }
    if not use_mcp:
        with conversation():
            agent = build_agent(served_models=served)
            return await run_with_approvals(agent, question, **options)
    # The server process lives for the duration of this block, then is shut down.
    async with bank_mcp_server() as server:
        agent = build_agent(served_models=served, mcp_servers=[server])
        return await run_with_approvals(agent, question, **options)


def main() -> int:
    args = sys.argv[1:]
    use_mcp = bool(args) and args[0] == "--mcp"  # only as the first argument
    words = args[1:] if use_mcp else args
    if not words:
        print('Usage: python run_agent.py [--mcp] "<your question>"')
        return 1
    question = " ".join(words)

    served = ServedModelLog()
    start = time.perf_counter()
    decisions: list[ApprovalDecision] = []
    try:
        result = asyncio.run(run(question, use_mcp, served, decisions))
    except Exception:
        print_decisions(decisions)  # an approved freeze must be visible even if the run failed
        raise
    latency_s = time.perf_counter() - start
    # Each model call is one raw response; this is what counts against API limits.
    model_requests = len(result.raw_responses)

    # Collect tool calls from the run's items; these are what later labs will evaluate.
    tool_calls = [
        (item.raw_item.name, item.raw_item.arguments)
        for item in result.new_items
        if isinstance(item, ToolCallItem)
    ]

    print("=== Final answer ===")
    print(result.final_output)
    print(f"\n=== Tool calls ({'MCP server' if use_mcp else 'direct'}) ===")
    if not tool_calls:
        print("(none)")
    for i, (name, args) in enumerate(tool_calls, start=1):
        print(f"{i}. {name}({args})")
    print_decisions(decisions)
    print("\n=== Run stats ===")
    print(f"Latency: {latency_s:.2f}s")
    print(f"Model requests: {model_requests}")
    print(f"Served by: {', '.join(served.take()) or 'not recorded'}")
    usage = served.take_usage()
    cost = format_cost(usage.cost_usd)  # same wording as the eval reports
    print(f"Tokens: {usage.input_tokens:,} in / {usage.output_tokens:,} out; cost {cost}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
