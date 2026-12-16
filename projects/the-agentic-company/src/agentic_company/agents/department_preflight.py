"""Coordinated preflight across a department draft set, and stored-plan lookup.

Called by :mod:`agentic_company.agents.departments`.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Sequence, TypeVar

import duckdb
from pydantic import BaseModel

from agentic_company.agents import (
    dashboards,
    personas,
    preflight,
)
from agentic_company.agents.base import (
    AgentRunner,
    handle_agent_failure,
)
from agentic_company.agents.department_replay import (
    discard_decision as _discard_decision,
)
from agentic_company.agents.department_drafts import AgentPhaseResult, Draft
from agentic_company.agents.department_recording import (
    decision_id as _decision_id,
    record_decision as _record_decision,
)
from agentic_company.config import Settings


M = TypeVar("M", bound=BaseModel)


def run_coordinated_preflight(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    runner: AgentRunner,
    sim_date: date,
    nudges: Sequence[str],
    result: AgentPhaseResult,
    drafts: list[Draft],
    *,
    context_plans: dict[str, BaseModel] | None = None,
) -> None:
    """Check a draft set before any of its deferred appliers mutate state."""
    plans = {
        draft.role: draft.decision
        for draft in drafts
        if draft.decision is not None
    }
    if not plans:
        return
    check = preflight.preflight_plans(
        conn,
        settings,
        sim_date,
        plans,
        context_plans=context_plans,
    )
    preflight.record_preflight(conn, check)
    if not check.has_material:
        return
    by_role = {draft.role: draft for draft in drafts}
    for role in sorted({item.role for item in check.material}):
        draft = by_role.get(role)
        if draft is None or draft.decision is None:
            # A material diagnostic owned by a context-only plan cannot be
            # repaired by the current draft set. Keep the evidence visible and
            # leave the current plans untouched; the owner will get its own
            # repair turn in the cadence that authored it.
            continue
        try:
            briefing = dashboards.render_briefing(
                role, conn, sim_date, nudges, settings
            )
            draft_payload = json.dumps(
                draft.decision.model_dump(mode="json"),
                default=str,
            )
            repair_prompt = (
                f"{briefing}\n\n## Current typed draft\n"
                f"{draft_payload}\n\n"
                "## Coordinated preflight findings\n"
                "The typed draft above conflicts with another current plan. "
                "Make one bounded repair to your owned fields and return a "
                "complete replacement object.\n"
                f"{json.dumps(check.as_dict(), default=str)}"
            )
            repaired, call_id = runner.call_structured_logged(
                role,
                f"{draft.purpose}_coordinated_preflight_repair",
                personas.persona_for(role, settings),
                repair_prompt,
                draft.response_model,
                sim_date,
                conn,
            )
            repaired_check = preflight.preflight_plan(
                conn, settings, sim_date, role, repaired
            )
            repaired_check = preflight.PreflightResult(
                repaired_check.sim_date,
                repaired_check.role,
                repaired_check.diagnostics,
                repair_attempted=True,
            )
            preflight.record_preflight(
                conn,
                repaired_check,
                decision_id=_decision_id(
                    sim_date, role, draft.decision_suffix
                ),
            )
            if repaired_check.has_material:
                raise preflight.PreflightRepairError(repaired_check)
            draft.decision = repaired
            _record_decision(
                conn,
                sim_date,
                role,
                repaired,
                call_id,
                decision_suffix=draft.decision_suffix,
                write_memo=draft.write_memo,
            )
        except Exception as exc:
            handle_agent_failure(
                settings,
                conn,
                sim_date,
                role,
                f"{draft.purpose}_coordinated_preflight_repair",
                exc,
                degraded_note=(
                    "coordinated preflight repair failed; the role's plan "
                    "was not applied this period"
                ),
            )
            _discard_decision(
                conn,
                sim_date,
                role,
                draft.decision_suffix,
            )
            draft.decision = None
            if role in result.ran:
                result.ran.remove(role)
            result.failed.append(role)

    final_plans = {
        draft.role: draft.decision
        for draft in drafts
        if draft.decision is not None
    }
    if not final_plans:
        return
    final = preflight.preflight_plans(
        conn,
        settings,
        sim_date,
        final_plans,
        context_plans=context_plans,
    )
    preflight.record_preflight(conn, final)
    for item in final.material:
        draft = by_role.get(item.role)
        if draft is None or draft.decision is None:
            continue
        _discard_decision(
            conn,
            sim_date,
            item.role,
            draft.decision_suffix,
        )
        draft.decision = None
        if item.role in result.ran:
            result.ran.remove(item.role)
        if item.role not in result.failed:
            result.failed.append(item.role)


def stored_plan(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    agent_role: str,
    model: type[M],
    sim_date: date,
) -> M | None:
    """Load one exact-date typed decision for coordinated context checks."""
    row = conn.execute(
        "SELECT payload, rationale, memo_summary "
        "FROM ground_truth.decisions "
        "WHERE decision_type = ? AND agent_role = ? AND sim_date = ? "
        "ORDER BY decision_id DESC LIMIT 1",
        [decision_type, agent_role, sim_date],
    ).fetchone()
    if row is None:
        return None
    payload = row[0]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    if not isinstance(payload, dict):
        return None
    payload = {
        **payload,
        "rationale": str(row[1] or ""),
        "memo_summary": str(row[2] or ""),
    }
    try:
        return model.model_validate(payload)
    except Exception:
        return None
