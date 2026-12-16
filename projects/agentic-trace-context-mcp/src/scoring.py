"""Scoring: the submitted JSON object, checked by upstream `score()`.

This is the only module that touches the answer key. A question counts as
correct when the agent submitted a schema-valid object, made at least one MCP
call (upstream's runners require `calls` too), and upstream `score()` accepts
the object. Spend on wrong answers still counts toward spend per correct answer.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src import upstream

# correctness labels (also used by `atm summary`)
CORRECT = "correct"
INCORRECT = "incorrect"
NO_SUBMISSION = "no_submission"
NO_MCP_CALLS = "no_mcp_calls"
ERROR = "error"


@dataclass(frozen=True)
class ScoreResult:
    is_correct: bool
    correctness: str
    reason: str | None = None


def score_answer(
    case_id: str,
    found: Any,
    answer_key: dict,
    *,
    mcp_calls: int,
    run_error: str | None = None,
    scorer: Callable[[str, Any, dict], bool] | None = None,
) -> ScoreResult:
    """Score one question. `scorer` defaults to upstream `score`."""
    if found is None:
        if run_error:
            return ScoreResult(False, ERROR, run_error[:300])
        return ScoreResult(False, NO_SUBMISSION, "agent did not submit a valid answer")
    if mcp_calls <= 0:
        return ScoreResult(False, NO_MCP_CALLS, "answered without any MCP call")
    if case_id not in answer_key:
        return ScoreResult(False, ERROR, f"case {case_id!r} missing from answer key")
    scorer = scorer or upstream.upstream_score
    try:
        ok = bool(scorer(case_id, found, answer_key))
    except Exception as exc:  # noqa: BLE001 — a malformed answer is a wrong answer.
        return ScoreResult(False, INCORRECT, f"scorer raised {type(exc).__name__}")
    return ScoreResult(ok, CORRECT if ok else INCORRECT, None if ok else "scorer rejected answer")
