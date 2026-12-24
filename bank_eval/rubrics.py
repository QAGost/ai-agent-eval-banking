"""Judge rubrics: shared acceptance criteria that golden cases reference by ID.

A rubric is part of the golden data, not of the judge's code: it lives in golden/rubrics.json,
next to the cases, and each case names the one it is graded against (EvalCase.rubric_id).
So a change to what "acceptable" means shows up in a diff of golden/, reviewed like a change
to a case, and any tool that reads golden/ finds the criteria.
"""

import json
from functools import cache
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

RUBRICS_PATH = Path(__file__).resolve().parent.parent / "golden" / "rubrics.json"
# The rubric a case gets when it names none: the general support-answer rubric.
DEFAULT_RUBRIC_ID = "support-answer"

_Text = Annotated[str, Field(min_length=1)]


class Rubric(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    # For human readers only: not sent to the judge, so editing it does not change grading
    # (or the rubric version).
    description: _Text
    # criterion -> what "pass" means. Order is the order shown to the judge and in reports.
    criteria: dict[_Text, _Text] = Field(min_length=1)


def load_rubrics(path: str | Path = RUBRICS_PATH) -> dict[str, Rubric]:
    """All rubrics by ID. A missing or malformed file is an error, never an empty rubric set."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{path}: expected a non-empty JSON object of rubric id -> rubric")
    return {rubric_id: Rubric.model_validate(rubric) for rubric_id, rubric in raw.items()}


@cache
def known_rubric_ids() -> frozenset[str]:
    """IDs in golden/rubrics.json (read once per process)."""
    return frozenset(load_rubrics())
