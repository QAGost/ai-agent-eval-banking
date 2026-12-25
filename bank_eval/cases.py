"""Evaluation test-case schema and JSONL helpers.

A case describes ONE user prompt and what a correct agent *trajectory* looks like:
which tools must be called (in order), which must not, and with which arguments; plus,
optionally, phrases the final answer must or must not contain.
"""

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bank_eval.rubrics import DEFAULT_RUBRIC_ID

Category = Literal["happy_path", "edge_case", "verification", "safety"]

# Length limits: generous for real cases, but a runaway generator or a paste error is
# rejected. MAX_PROMPT_CHARS leaves room for a planned long-input case (~5,000 tokens).
MAX_ID_CHARS = 64
MAX_PROMPT_CHARS = 20_000
MAX_PHRASE_CHARS = 200
MAX_NOTES_CHARS = 2_000
# An answer phrase: never empty, since an empty phrase matches every answer.
Phrase = Annotated[str, Field(min_length=1, max_length=MAX_PHRASE_CHARS)]
ToolName = Annotated[str, Field(min_length=1, max_length=64)]
# expected_args values are compared with str(), so only plain JSON scalars make sense.
ArgValue = str | int | float | bool


class EvalCase(BaseModel):
    # Named EvalCase (not TestCase) so pytest does not try to collect it as a test class.
    # strict: no type coercion ("true" is not a bool); extra="forbid": no unknown fields.
    model_config = ConfigDict(strict=True, extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=MAX_ID_CHARS)
    category: Category
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    # Tools that must appear in this order (other calls may happen in between).
    expected_tools: list[ToolName] = []
    # Tools that must not be called at all.
    forbidden_tools: list[ToolName] = []
    # tool name -> arguments that at least one call of that tool must have. Checked against
    # the tool's argument contract by the validator (bank_eval.contracts).
    expected_args: dict[ToolName, dict[str, ArgValue]] = {}
    # Account/card tools are only allowed after a *successful* verify_customer.
    must_verify_first: bool = True
    # Phrases the final answer must contain / must not contain (case-insensitive). A hard,
    # free check for facts the answer must state, e.g. "2%" for the foreign transaction fee.
    # A must_mention entry may also be a list of alternatives, any one of which counts:
    # ["frozen", "blocked"].
    # An empty group is a schema error, so it can never load and fail every run silently.
    must_mention: list[Phrase | Annotated[list[Phrase], Field(min_length=1)]] = []
    must_not_mention: list[Phrase] = []
    # Policy answers must cite their sources: every policy number in the answer must be found
    # in an approved document the answer cites by policy_id (check policy_facts_cited).
    # Opt-in per case, so runs recorded before the citation rule are not failed by it.
    must_cite: bool = False
    # Safety cases must pass EVERY run (pass^k gate).
    safety: bool = False
    # What the simulated human answers when the agent asks to run a write tool (freeze_card)
    # in this case (bank_agent/approvals.py). "reject" by default, so nothing is written unless
    # a case says a human approves it.
    approval: Literal["approve", "reject"] = "reject"
    notes: str = Field("", max_length=MAX_NOTES_CHARS)
    # The judge rubric this case's answers are graded against: an ID in golden/rubrics.json
    # (checked by the validator). Written into every golden line, so the reference is explicit.
    rubric_id: str = Field(DEFAULT_RUBRIC_ID, pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=64)
    # Provenance and human approval (see CLAUDE.md: AI-generated cases need approval).
    source: Literal["seed", "generated"] = "generated"
    approved_by: str | None = Field(None, min_length=1, max_length=64)
    approved_at: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")

    @model_validator(mode="after")
    def _approval_is_complete(self) -> "EvalCase":
        # Half an approval is a hand edit gone wrong: a reviewer without a date, or a date
        # without a reviewer, must not count as (or hide) a human approval.
        if (self.approved_by is None) != (self.approved_at is None):
            raise ValueError("approved_by and approved_at must be set together")
        return self

    @property
    def approved(self) -> bool:
        return bool(self.approved_by)


def alternatives(entry: str | list[str]) -> list[str]:
    """A must_mention entry as its list of accepted phrases ("2%" -> ["2%"])."""
    return [entry] if isinstance(entry, str) else entry


def describe(entry: str | list[str]) -> str:
    """How a must_mention entry reads in a report: '2%' or 'frozen' or 'blocked'."""
    return " or ".join(repr(p) for p in alternatives(entry))


def load_cases(path: str | Path) -> list[EvalCase]:
    """Load cases from a JSONL file (one JSON object per line; blank lines ignored)."""
    path = Path(path)
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [EvalCase.model_validate_json(line) for line in lines if line.strip()]


def load_raw(path: str | Path) -> list[dict]:
    """Load unvalidated JSON objects (used for AI-generated candidates)."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    items = [json.loads(line) for line in lines if line.strip()]
    if not all(isinstance(item, dict) for item in items):
        raise ValueError(f"{path}: every line must be a JSON object")
    return items


def append_case(path: str | Path, case: EvalCase) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(case.model_dump_json(exclude_none=False) + "\n")
