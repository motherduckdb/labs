"""Shared data contracts and read-only SQL helpers for the action-surface gate."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable

import duckdb

from agentic_company.agents.base import AgentCallError, LineStopped

WEEKLY_ROLES = {"supply_chain", "warehouse", "finance", "marketing"}
MONTHLY_ROLES = {"ceo", "sales", "product"}


def classify_resumable_line_stop(exc: LineStopped) -> tuple[bool, str]:
    """Separate provider/model retry cases from product or business failures."""
    cause = exc.cause
    name = type(cause).__name__
    module = type(cause).__module__
    if isinstance(cause, AgentCallError):
        message = str(cause).lower()
        if (
            "finish_reason=length" in message
            or "finish_reason=max_tokens" in message
            or "finish_reason=max_output_tokens" in message
        ):
            return True, "provider_output_budget_exhausted"
        if "transport error" in message:
            return True, "provider_transport_exhausted"
        if "validation error(s)" in message:
            return True, "model_typed_contract_exhausted"
        if "no parseable json object" in message or "response was empty" in message:
            return True, "model_json_contract_exhausted"
        return True, "model_output_exhausted"
    if module.startswith(("openai", "httpx", "httpcore")):
        return True, f"provider:{name}"
    if name in {
        "APIConnectionError",
        "APITimeoutError",
        "RateLimitError",
        "InternalServerError",
        "ServiceUnavailableError",
    }:
        return True, f"provider:{name}"
    return False, f"product_or_business:{module}.{name}"


@dataclass(frozen=True)
class Observation:
    exception_id: str
    sim_date: date
    category: str
    owner_role: str
    cadence: str
    subject: str
    materiality: float
    summary: str
    evidence: dict[str, Any]
    visible_to_owner: bool | None = None


@dataclass
class Attempt:
    attempt_id: str
    sim_date: date
    role: str
    field: str
    kind: str
    subjects: list[str]
    decision_id: str
    summary: str
    # A decision row proves intent, not execution.  Extraction leaves the
    # outcome empty until a workflow event or an independently queryable applied
    # state proves what the handler did.
    outcome: str = ""
    outcome_reason: str | None = None
    outcome_ref: str | None = None
    outcome_event_type: str | None = None
    outcome_document_id: str | None = None
    next_briefing_date: date | None = None
    feedback_visible: bool | None = None


@dataclass
class ExceptionChain:
    exception_id: str
    category: str
    owner_role: str
    cadence: str
    subject: str
    first_observed: date
    last_observed: date
    observations: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    resolved: bool = False
    deadlocked: bool = False
    invisible: bool = False
    unexplained: bool = False
    consecutive_cadences_without_progress: int = 0
    terminal_outcome: str | None = None


@dataclass
class MemoMismatch:
    sim_date: date
    role: str
    decision_id: str
    promised_action: str
    required_field: str
    excerpt: str


@dataclass
class GateResult:
    start_date: date
    end_date: date
    cadence_counts: dict[str, int]
    chains: list[ExceptionChain]
    attempts: list[Attempt]
    memo_mismatches: list[MemoMismatch]
    phase_findings: list[str]
    integrity_findings: list[str]
    model_stats: dict[str, Any]
    final_state: dict[str, Any]
    explained_integrity_findings: list[dict[str, Any]] = field(
        default_factory=list
    )

    @property
    def failures(self) -> list[str]:
        out = [*self.phase_findings, *self.integrity_findings]
        out.extend(
            f"{chain.exception_id}: material exception was not visible to {chain.owner_role}"
            for chain in self.chains
            if chain.invisible
        )
        out.extend(
            f"{chain.exception_id}: no complete attempt/outcome/feedback chain"
            for chain in self.chains
            if chain.unexplained
        )
        out.extend(
            f"{chain.exception_id}: survived two cadences without progress"
            for chain in self.chains
            if chain.deadlocked
        )
        out.extend(
            f"{m.decision_id}: memo promises {m.promised_action} without {m.required_field}"
            for m in self.memo_mismatches
        )
        return out

    @property
    def ok(self) -> bool:
        return not self.failures


def _rows(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    params: Iterable[Any] = (),
) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, list(params))
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _one(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    params: Iterable[Any] = (),
) -> dict[str, Any]:
    rows = _rows(conn, sql, params)
    return rows[0] if rows else {}


def _safe_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}
