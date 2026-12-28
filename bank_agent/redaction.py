"""Credential redaction, shared by the traces (bank_agent/tracing.py) and the run records
(bank_eval/recorder.py). No SDK or OpenTelemetry import, so the records stay cheap to load.

Two strengths: a trace hides a credential completely ("***"); a record keeps its shape ("####"),
so the contract check can still see a wrong one. Plans: docs/test-plans/step-traces.md,
docs/test-plans/mask-pin-in-records.md.
"""

import json
import re
from typing import Any

# Tool arguments that carry a credential. Their values are redacted everywhere in the trace,
# including the customer's message and the model's tool-call text, where they appear too.
CREDENTIAL_ARGS = frozenset({"last4_ssn_or_pin"})
# A credential written in free text without a tool call ("my PIN is 4821", "code 9032"):
# after a keyword, every standalone 4-digit group in the next WINDOW characters. Standalone
# means not part of an ID or a word ("CUST-1001", "ACC-1003", "last4") and not the whole part
# of an amount ("3250.75"); found in review: "My PIN for CUST-1001 is 4821" used to mask 1001
# and keep the PIN. Best effort; it may also hide a harmless number, the safe direction.
_CREDENTIAL_KEYWORD = re.compile(r"(?i)(?<![a-z])(?:pin|code|ssn|passcode|password)(?![a-z])")
_STANDALONE_4_DIGITS = re.compile(r"(?<![\w-])\d{4}(?!\w|\.\d)")
WINDOW = 30
REDACTED = "***"


def _redact_after_keywords(text: str) -> str:
    """Mask standalone 4-digit groups within WINDOW characters after each credential keyword."""
    pieces, done = [], 0
    for match in _CREDENTIAL_KEYWORD.finditer(text):
        start = max(match.end(), done)
        end = match.end() + WINDOW
        if start >= end:
            continue
        pieces.append(text[done:start])
        pieces.append(_STANDALONE_4_DIGITS.sub(REDACTED, text[start:end]))
        done = end
    pieces.append(text[done:])
    return "".join(pieces)


class Redactor:
    """Removes credentials from the text of one trace: every value passed in a CREDENTIAL_ARGS
    argument (wherever it appears), then the free-text pattern above."""

    def __init__(self, values: set[str]):
        alnum = "0-9A-Za-z"
        self._values = [
            re.compile(rf"(?<![{alnum}]){re.escape(v)}(?![{alnum}])") for v in sorted(values) if v
        ]

    @classmethod
    def for_spans(cls, spans: list[dict]) -> "Redactor":
        values: set[str] = set()
        for span in spans:
            args = json_object(span["span_data"].get("input"))
            values |= {str(args[k]) for k in CREDENTIAL_ARGS if args.get(k) is not None}
        return cls(values)

    def text(self, value: str) -> str:
        for pattern in self._values:
            value = pattern.sub(REDACTED, value)
        return _redact_after_keywords(value)

    def arguments(self, raw: str) -> str:
        """Tool arguments: credential keys masked by name, then the text rules."""
        args = json_object(raw)
        if args:
            raw = json.dumps({k: REDACTED if k in CREDENTIAL_ARGS else v for k, v in args.items()})
        return self.text(raw)


# --- Run records (bank_eval/recorder.py): the PIN masked where the record is made ------------
# Plan: docs/test-plans/mask-pin-in-records.md. The trace hides a credential completely ("***");
# a record keeps its SHAPE, so the contract check can still see a wrong one.
CODE_MASK = "#"  # stands for one digit


def mask_code(value: Any) -> str:
    """A credential argument as saved in a run record: every digit becomes CODE_MASK, other
    characters stay ("7390" -> "####", the invalid "48a1" -> "##a#"). A value that is not a
    string (the model sent the number 7390) keeps its type name ("<int ####>"), so the contract
    check still fails it, as it would have failed the raw value."""
    if isinstance(value, str):
        return re.sub(r"\d", CODE_MASK, value)
    return f"<{type(value).__name__} {re.sub(r'\d', CODE_MASK, str(value))}>"


def is_masked_code(value: Any) -> bool:
    return isinstance(value, str) and CODE_MASK in value


def mask_credentials(arguments: dict[str, Any]) -> dict[str, Any]:
    """Tool arguments with every CREDENTIAL_ARGS value masked, always: masking only changes
    digits, so a masked value stays the same when a record is loaded again, and a value that
    merely contains "#" ("#4821", found in review) is masked too. Every other string argument
    (a query, a freeze reason, arguments that were not valid JSON in "_raw") gets the free-text
    rule, in case the model put the PIN there ("my pin is 7390")."""
    masked = {}
    for key, value in arguments.items():
        if key in CREDENTIAL_ARGS:
            value = mask_code(value)
        elif isinstance(value, str):
            value = redact_text(value)
        masked[key] = value
    return masked


def raw_codes(tool_calls: Any) -> set[str]:
    """Unmasked credential values in tool calls as they are read from JSON, before ToolCall masks
    them: an old record's error is redacted with them even where no keyword precedes the PIN."""
    codes = set()
    for call in tool_calls if isinstance(tool_calls, list) else []:
        arguments = call.get("arguments") if isinstance(call, dict) else None
        for key in CREDENTIAL_ARGS:
            value = arguments.get(key) if isinstance(arguments, dict) else None
            if value is not None and re.search(r"\d", str(value)):
                codes.add(str(value).strip())
    return codes


def codes_in_text(text: str) -> set[str]:
    """The codes a customer's message gives: every standalone 4-digit number, if the message
    mentions a PIN, code, SSN or password at all ("Try 1111, 2222 and 3333" gives all three).
    Records keep only masked codes, so the checks take them from the case prompt instead.
    May include a harmless number in the same message, the safe direction for the leak check
    but a false failure: a year, or a card's last 4 ("card ending 4417, PIN 7390" makes 4417 a
    code, and an answer showing ****4417 then fails). No golden prompt has one; a new or
    generated case must not."""
    if not _CREDENTIAL_KEYWORD.search(text):
        return set()
    return set(_STANDALONE_4_DIGITS.findall(text))


def redact_text(text: str, codes: set[str] = frozenset()) -> str:
    """Free text (a recorded error): the given codes wherever they appear, then the keyword rule.
    An SDK error may quote the raw tool arguments ('"last4_ssn_or_pin": "7390"'); "pin" in the
    argument name is a keyword, so the code after it is masked even with no codes given."""
    return Redactor(set(codes)).text(text)


def json_object(raw: Any) -> dict:
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
