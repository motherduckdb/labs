"""Managed-spend capacity and the paid-media execution haircut.

Marketing still spends every dollar authorized by its standing plan.  Headcount
controls how much of that spend is managed effectively: dollars above the
team's monthly capacity produce only a bounded fraction of their normal demand
response.  The accounting and ad-spend rows keep the actual dollars, while this
module supplies the effective dollars used by the sessions model.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Mapping

import duckdb

from agentic_company.engine.backoffice_capacity import load_for
from agentic_company.engine.context import DayContext

DEPARTMENT_ID = "DEPT-MARKETING"
MONTH_DAYS = 30.0


@dataclass(frozen=True)
class SpendExecution:
    actual_spend: float
    managed_spend: float
    overflow_spend: float
    effective_spend: float
    effectiveness_ratio: float


def execute_spend(
    spend_by_channel: Mapping[str, float],
    *,
    monthly_capacity: float,
    overflow_efficiency: float,
) -> tuple[dict[str, float], SpendExecution]:
    """Return channel-level effective spend without changing actual spend."""
    actual = sum(max(0.0, float(value)) for value in spend_by_channel.values())
    daily_capacity = max(0.0, float(monthly_capacity)) / MONTH_DAYS
    managed = min(actual, daily_capacity)
    overflow = max(0.0, actual - managed)
    efficiency = min(1.0, max(0.0, float(overflow_efficiency)))
    effective = managed + overflow * efficiency
    ratio = effective / actual if actual > 0 else 1.0
    adjusted = {
        channel: round(max(0.0, float(value)) * ratio, 8)
        for channel, value in spend_by_channel.items()
    }
    return adjusted, SpendExecution(
        actual_spend=actual,
        managed_spend=managed,
        overflow_spend=overflow,
        effective_spend=effective,
        effectiveness_ratio=ratio,
    )


def execute_current_spend(
    ctx: DayContext,
    spend_by_channel: Mapping[str, float],
) -> dict[str, float]:
    """Apply today's published Marketing capacity to today's paid spend."""
    load = load_for(ctx.conn, ctx.sim_date, DEPARTMENT_ID)
    if load is None:
        heads = _headcount(ctx.conn)
        capacity = (
            heads * ctx.params.backoffice.marketing_spend_per_head_month
        )
    else:
        capacity = load.capacity
    adjusted, execution = execute_spend(
        spend_by_channel,
        monthly_capacity=capacity,
        overflow_efficiency=(
            ctx.params.backoffice.marketing_overflow_efficiency
        ),
    )
    ctx.metrics.update(
        {
            "marketing_managed_capacity_monthly": round(capacity, 2),
            "marketing_overflow_spend": round(execution.overflow_spend, 2),
            "marketing_effective_spend": round(
                execution.effective_spend, 2
            ),
            "marketing_spend_effectiveness": round(
                execution.effectiveness_ratio, 6
            ),
        }
    )
    return adjusted


def effective_adstock_carry(
    conn: duckdb.DuckDBPyConnection,
    *,
    start_date: date,
    end_date: date,
    channel_decay: Mapping[str, float],
    overflow_efficiency: float,
) -> dict[str, float]:
    """Rebuild historical adstock from effective, not merely paid, dollars."""
    rows = conn.execute(
        """
        SELECT a.sim_date, a.channel, coalesce(a.spend, 0)::DOUBLE,
               l.capacity::DOUBLE
        FROM marketing.ad_spend_daily a
        LEFT JOIN hr.department_load_daily l
          ON l.sim_date = a.sim_date
         AND l.department_id = ?
        WHERE a.sim_date >= ? AND a.sim_date < ?
        ORDER BY a.sim_date, a.channel
        """,
        [DEPARTMENT_ID, start_date, end_date],
    ).fetchall()
    by_day: dict[date, dict[str, float]] = {}
    capacities: dict[date, float | None] = {}
    for sim_date, channel, spend, capacity in rows:
        by_day.setdefault(sim_date, {})[str(channel)] = float(spend or 0)
        capacities[sim_date] = (
            float(capacity) if capacity is not None else None
        )

    carry: dict[str, float] = {}
    for sim_date, spend_by_channel in by_day.items():
        capacity = capacities.get(sim_date)
        if capacity is None:
            adjusted = spend_by_channel
        else:
            adjusted, _ = execute_spend(
                spend_by_channel,
                monthly_capacity=capacity,
                overflow_efficiency=overflow_efficiency,
            )
        age = (end_date - sim_date).days
        for channel, spend in adjusted.items():
            decay = float(channel_decay.get(channel, 0.0))
            carry[channel] = carry.get(channel, 0.0) + spend * (decay**age)
    return carry


def _headcount(conn: duckdb.DuckDBPyConnection) -> int:
    row = conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = ?",
        [DEPARTMENT_ID],
    ).fetchone()
    return int(row[0] or 0) if row else 0


__all__ = [
    "DEPARTMENT_ID",
    "SpendExecution",
    "effective_adstock_carry",
    "execute_current_spend",
    "execute_spend",
]
