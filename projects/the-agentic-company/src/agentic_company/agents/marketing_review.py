"""Deterministic review contract for weekly paid-spend decisions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from typing import Any

import duckdb

from agentic_company import department_kpis
from agentic_company.agents import marketing_budget
from agentic_company.engine import marketing_planning


# Revenue ROAS is not contribution margin, so the scale gate uses a conservative
# hurdle rather than treating every positive revenue dollar as profitable.
MARGINAL_ROAS_HURDLE = department_kpis.PAID_CONTRIBUTION_REVENUE_HURDLE
PLAN_MATCH_TOLERANCE = 1.0


@dataclass(frozen=True)
class MarketingSpendReview:
    budget: marketing_budget.MarketingBudgetPosition
    projection: marketing_planning.SpendScaleProjection | None
    acquisition_performance: marketing_planning.AcquisitionPerformance
    requested_weekly_spend: float
    action: str | None
    reason_code: str | None
    explanation: str
    scale_opportunity: bool
    envelope_reduction_required: bool
    disposition_supported: bool
    @property
    def current_weekly_spend(self) -> float:
        if self.projection is not None:
            return self.projection.current_weekly_spend
        return self.budget.current_weekly_plan


def review(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: Any,
) -> MarketingSpendReview:
    """Compare a typed plan with the same shadow economics shown in briefing."""
    budget = marketing_budget.marketing_budget_position(conn, sim_date)
    acquisition_performance = marketing_planning.trailing_acquisition_performance(
        conn, sim_date
    )
    standing_by_channel = marketing_budget.standing_weekly_spend_by_channel(
        conn, sim_date
    )
    projection = marketing_planning.project_weekly_spend_scale(
        conn,
        sim_date,
        weekly_ceiling=budget.weekly_ceiling,
        monthly_capacity=budget.team_monthly_capacity,
        current_weekly_spend_by_channel=standing_by_channel,
    )
    if projection is not None:
        budget = marketing_budget.marketing_budget_position(
            conn,
            sim_date,
            current_weekly_plan=projection.current_weekly_spend,
            team_monthly_capacity=budget.team_monthly_capacity,
        )
    requested_by_channel = (
        getattr(plan, "requested_spend_by_channel", None)
        or getattr(plan, "spend_by_channel", {})
        or {}
    )
    requested = sum(
        max(0.0, float(value))
        for channel, value in requested_by_channel.items()
        if channel in marketing_budget.PAID_SPEND_PATHS
    )
    disposition = getattr(plan, "paid_spend_disposition", None)
    action = str(disposition.action) if disposition is not None else None
    reason = str(disposition.reason) if disposition is not None else None
    explanation = (
        str(disposition.explanation) if disposition is not None else ""
    )
    current = (
        projection.current_weekly_spend
        if projection is not None
        else budget.current_weekly_plan
    )
    marginal = (
        projection.modeled_marginal_roas
        if projection is not None
        else None
    )
    candidate = (
        projection.candidate_weekly_spend
        if projection is not None
        else current
    )
    scale_opportunity = bool(
        budget.weekly_ceiling is not None
        and budget.weekly_ceiling > current + 0.01
        and candidate > current + 0.01
        and marginal is not None
        and marginal >= MARGINAL_ROAS_HURDLE
    )
    envelope_reduction_required = bool(
        budget.weekly_ceiling is not None
        and budget.weekly_ceiling < current - 0.01
    )
    supported = (
        not scale_opportunity and not envelope_reduction_required
        if action is None
        else _disposition_supported(
            conn,
            sim_date,
            budget=budget,
            projection=projection,
            acquisition_performance=acquisition_performance,
            requested=requested,
            action=action,
            reason=reason,
        )
    )
    return MarketingSpendReview(
        budget=budget,
        projection=projection,
        acquisition_performance=acquisition_performance,
        requested_weekly_spend=requested,
        action=action,
        reason_code=reason,
        explanation=explanation,
        scale_opportunity=scale_opportunity,
        envelope_reduction_required=envelope_reduction_required,
        disposition_supported=supported,
    )


def persist(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: Any,
    *,
    applied_spend_by_channel: dict[str, float],
) -> MarketingSpendReview:
    """Persist the evidence and disposition that produced the effective plan."""
    result = review(conn, sim_date, plan)
    projection = result.projection
    applied = sum(max(0.0, float(value)) for value in applied_spend_by_channel.values())
    action = result.action or (
        "not_required"
        if not result.scale_opportunity
        and not result.envelope_reduction_required
        else "undispositioned"
    )
    conn.execute(
        "INSERT OR REPLACE INTO marketing.spend_planning_reviews "
        "(review_id, sim_date, decision_id, action, reason_code, explanation, "
        " current_weekly_spend, requested_weekly_spend, applied_weekly_spend, "
        " weekly_ceiling, managed_capacity_monthly, scale_candidate_weekly, "
        " modeled_incremental_revenue, modeled_marginal_roas, "
        " limiting_constraint, scale_opportunity, disposition_supported, detail) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            f"MKT-SPEND-REVIEW-{sim_date:%Y%m%d}",
            sim_date,
            f"DEC-{sim_date:%Y%m%d}-marketing",
            action,
            result.reason_code,
            result.explanation,
            round(result.current_weekly_spend, 2),
            round(result.requested_weekly_spend, 2),
            round(applied, 2),
            result.budget.weekly_ceiling,
            result.budget.team_monthly_capacity,
            projection.candidate_weekly_spend if projection else None,
            projection.modeled_incremental_revenue if projection else None,
            projection.modeled_marginal_roas if projection else None,
            projection.limiting_constraint if projection else None,
            result.scale_opportunity,
            result.disposition_supported,
            json.dumps(
                {
                    "hurdle_roas": MARGINAL_ROAS_HURDLE,
                    "monthly_envelope": result.budget.monthly_envelope,
                    "weekly_headroom": result.budget.weekly_headroom,
                    "realized_roas": result.acquisition_performance.realized_roas,
                    "stockout_adjusted_roas": (
                        result.acquisition_performance.stockout_adjusted_roas
                    ),
                    "weighted_stockout_share": (
                        result.acquisition_performance.weighted_stockout_share
                    ),
                    "unserved_launch_units": (
                        result.acquisition_performance.unserved_launch_units
                    ),
                }
            ),
        ],
    )
    return result


def _disposition_supported(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    budget: marketing_budget.MarketingBudgetPosition,
    projection: marketing_planning.SpendScaleProjection | None,
    acquisition_performance: marketing_planning.AcquisitionPerformance,
    requested: float,
    action: str | None,
    reason: str | None,
) -> bool:
    if action is None:
        return False
    current = (
        projection.current_weekly_spend
        if projection is not None
        else budget.current_weekly_plan
    )
    marginal = projection.modeled_marginal_roas if projection else None
    applied = requested
    if budget.weekly_ceiling is not None:
        applied = min(applied, max(0.0, budget.weekly_ceiling))
    if action == "scale":
        candidate = (
            projection.candidate_weekly_spend
            if projection is not None
            else current
        )
        return (
            reason == "modeled_marginal_return"
            and applied >= candidate - PLAN_MATCH_TOLERANCE
            and candidate > current + PLAN_MATCH_TOLERANCE
            and marginal is not None
            and marginal >= MARGINAL_ROAS_HURDLE
        )
    if action == "reduce" and applied >= current - PLAN_MATCH_TOLERANCE:
        return False
    if action == "hold" and abs(applied - current) > PLAN_MATCH_TOLERANCE:
        return False
    if reason in {"accepted_opportunity_cost", "measurement_uncertainty"}:
        return action == "hold"
    if reason == "marginal_return_below_hurdle":
        if (
            acquisition_performance.realized_roas is not None
            and acquisition_performance.realized_roas < MARGINAL_ROAS_HURDLE
            and acquisition_performance.stockout_adjusted_roas is not None
            and acquisition_performance.stockout_adjusted_roas >= MARGINAL_ROAS_HURDLE
            and acquisition_performance.weighted_stockout_share >= 0.2
        ):
            return False
        return marginal is None or marginal < MARGINAL_ROAS_HURDLE
    if reason == "ceo_envelope":
        ceiling = budget.weekly_ceiling
        if ceiling is None or ceiling > current + PLAN_MATCH_TOLERANCE:
            return False
        if action == "reduce":
            return (
                ceiling < current - PLAN_MATCH_TOLERANCE
                and applied <= ceiling + PLAN_MATCH_TOLERANCE
            )
        return (
            action == "hold"
            and abs(applied - current) <= PLAN_MATCH_TOLERANCE
        )
    if reason == "managed_capacity":
        capacity = budget.team_monthly_capacity
        return capacity is not None and capacity <= current * 30.0 / 7.0 + 0.01
    if reason == "inventory_risk":
        return acquisition_performance.weighted_stockout_share >= 0.2
    return False




__all__ = [
    "MARGINAL_ROAS_HURDLE",
    "MarketingSpendReview",
    "persist",
    "review",
]
