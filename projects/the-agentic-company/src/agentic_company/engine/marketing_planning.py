"""No-RNG, read-only counterfactuals for paid-spend planning.

The observed ROAS table is blended attribution: paid-channel bookings include
traffic produced by the channel's base audience and prior adstock.  This module
answers a different question by projecting the same seven days twice and
subtracting the standing-plan arm from a bounded scale arm.  Common base
traffic and starting adstock therefore cannot be mistaken for incremental
revenue from the proposed spend increase.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Mapping

import duckdb

from agentic_company.engine import marketing_capacity
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.dtc import catalog_state
from agentic_company.engine.params import PAID_CHANNELS, WorldParams, resolve_params
from agentic_company.state import read_state

HORIZON_DAYS = 7
SHADOW_SCALE_FACTOR = 1.20


@dataclass(frozen=True)
class ChannelSpendProjection:
    channel: str
    current_weekly_spend: float
    candidate_weekly_spend: float
    modeled_incremental_sessions: float
    modeled_incremental_orders: float
    modeled_incremental_revenue: float
    modeled_marginal_roas: float | None


@dataclass(frozen=True)
class SpendScaleProjection:
    """Advisory economics only; this object never changes the standing plan."""

    sim_date: date
    horizon_days: int
    current_weekly_spend: float
    candidate_weekly_spend: float
    modeled_incremental_sessions: float
    modeled_incremental_orders: float
    modeled_incremental_revenue: float
    modeled_marginal_roas: float | None
    limiting_constraint: str
    channels: tuple[ChannelSpendProjection, ...]


@dataclass(frozen=True)
class BlendedAttributedPerformance:
    spend: float
    attributed_revenue: float
    roas: float | None


@dataclass(frozen=True)
class AcquisitionPerformance:
    """Realized paid acquisition alongside a stockout-free model signal."""

    spend: float
    sessions: int
    orders: int
    attributed_revenue: float
    realized_conversion: float | None
    realized_roas: float | None
    weighted_stockout_share: float
    unserved_launch_units: int
    stockout_adjusted_conversion: float | None
    stockout_adjusted_orders: float | None
    stockout_adjusted_revenue: float | None
    stockout_adjusted_roas: float | None


def trailing_acquisition_performance(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    days: int = 28,
) -> AcquisitionPerformance:
    """Return realized and explicitly modeled stockout-free acquisition signals."""
    start_date = sim_date - timedelta(days=days)
    funnel_rows = conn.execute(
        """
        WITH funnel AS (
            SELECT channel, sum(sessions)::BIGINT AS sessions,
                   sum(orders)::BIGINT AS orders,
                   sum(revenue)::DOUBLE AS revenue
            FROM dtc.web_sessions_daily
            WHERE sim_date >= ? AND sim_date < ?
              AND channel IN ('paid_search', 'paid_social', 'affiliate')
            GROUP BY channel
        ), spend AS (
            SELECT channel, sum(spend)::DOUBLE AS spend,
                   sum(attributed_revenue)::DOUBLE AS attributed_revenue
            FROM marketing.ad_spend_daily
            WHERE sim_date >= ? AND sim_date < ?
              AND channel IN ('paid_search', 'paid_social', 'affiliate')
            GROUP BY channel
        )
        SELECT coalesce(f.channel, s.channel) AS channel,
               coalesce(s.spend, 0)::DOUBLE AS spend,
               coalesce(f.sessions, 0)::BIGINT AS sessions,
               coalesce(f.orders, 0)::BIGINT AS orders,
               coalesce(s.attributed_revenue, f.revenue, 0)::DOUBLE
                   AS attributed_revenue
        FROM funnel f
        FULL OUTER JOIN spend s USING (channel)
        """,
        [start_date, sim_date, start_date, sim_date],
    ).fetchall()
    stockout_rows = conn.execute(
        """
        SELECT i.sim_date,
               sum(CASE WHEN coalesce(i.available_units, 0) <= 0
                        THEN greatest(coalesce(s.demand_index, 0), 0)
                        ELSE 0 END)::DOUBLE
               / nullif(sum(greatest(coalesce(s.demand_index, 0), 0)), 0)
                   AS stockout_share
        FROM ops.inventory_snapshots i
        JOIN catalog.skus s USING (sku)
        WHERE i.sim_date >= ? AND i.sim_date < ?
          AND coalesce(s.is_active, true)
        GROUP BY i.sim_date
        """,
        [start_date, sim_date],
    ).fetchall()
    daily_rows = conn.execute(
        """
        SELECT sim_date, channel, sum(sessions)::BIGINT AS sessions
        FROM dtc.web_sessions_daily
        WHERE sim_date >= ? AND sim_date < ?
          AND channel IN ('paid_search', 'paid_social', 'affiliate')
        GROUP BY sim_date, channel
        """,
        [start_date, sim_date],
    ).fetchall()
    daily_sessions = {
        (row[0], row[1]): int(row[2] or 0) for row in daily_rows
    }
    spend = sum(float(row[1] or 0.0) for row in funnel_rows)
    sessions = sum(int(row[2] or 0) for row in funnel_rows)
    orders = sum(int(row[3] or 0) for row in funnel_rows)
    revenue = sum(float(row[4] or 0.0) for row in funnel_rows)
    stockout_by_day = {
        row[0]: float(row[1] or 0.0) for row in stockout_rows
    }
    daily_total_sessions = {
        day: sum(
            count for (row_day, _channel), count in daily_sessions.items()
            if row_day == day
        )
        for day in (start_date + timedelta(days=offset) for offset in range(days))
    }
    weighted_stockout_share = (
        sum(
            stockout_by_day.get(day, 0.0) * day_sessions
            for day, day_sessions in daily_total_sessions.items()
        )
        / sessions
        if sessions > 0
        else 0.0
    )
    launch_row = conn.execute(
        """
        SELECT coalesce(
            sum(greatest(
                value / 7.0 - coalesce(i.available_units, 0), 0
            )), 0
        )::DOUBLE
        FROM ground_truth.params_daily p
        LEFT JOIN ops.inventory_snapshots i
          ON i.sim_date = p.sim_date
         AND i.sku = split_part(p.param_path, '.', 2)
        WHERE p.sim_date >= ? AND p.sim_date < ?
          AND p.param_path LIKE 'sku_launch_weekly_demand.%'
        """,
        [start_date, sim_date],
    ).fetchone()
    launch_units = int(round(float(launch_row[0] or 0.0))) if launch_row else 0
    state = read_state(conn)
    adjusted_orders = 0.0
    weighted_sessions = 0
    if state is not None:
        tick = TickContext.load(conn, state.seed, state.company_profile)
        modeled_by_day = {}
        for offset in range(days):
            day = start_date + timedelta(days=offset)
            params = resolve_params(
                conn,
                day,
                company_profile=state.company_profile,
                persist=False,
                include_private_events=True,
            )
            modeled_by_day[day] = (
                params,
                catalog_state(build_day_context(tick, day, params)),
            )
        for (day, channel), day_sessions in daily_sessions.items():
            if day_sessions <= 0:
                continue
            params, catalog = modeled_by_day[day]
            rate = _expected_conversion_rate(
                params,
                channel,
                stockout_share=0.0,
                avg_price=catalog.avg_price,
                reference_price=catalog.reference_price,
                avg_discount=catalog.avg_discount,
            )
            adjusted_orders += day_sessions * rate
            weighted_sessions += day_sessions
    average_order_value = revenue / orders if orders > 0 else 0.0
    adjusted_conversion = (
        adjusted_orders / weighted_sessions if weighted_sessions > 0 else None
    )
    adjusted_revenue = (
        adjusted_orders * average_order_value
        if weighted_sessions > 0 and average_order_value > 0
        else None
    )
    return AcquisitionPerformance(
        spend=spend,
        sessions=sessions,
        orders=orders,
        attributed_revenue=revenue,
        realized_conversion=orders / sessions if sessions > 0 else None,
        realized_roas=revenue / spend if spend > 0 else None,
        weighted_stockout_share=weighted_stockout_share,
        unserved_launch_units=launch_units,
        stockout_adjusted_conversion=adjusted_conversion,
        stockout_adjusted_orders=adjusted_orders if adjusted_conversion is not None else None,
        stockout_adjusted_revenue=adjusted_revenue,
        stockout_adjusted_roas=(
            adjusted_revenue / spend
            if adjusted_revenue is not None and spend > 0
            else None
        ),
    )

def trailing_blended_attributed_performance(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    days: int = 28,
) -> BlendedAttributedPerformance:
    """Return the existing bookings attribution with an explicit label."""
    row = conn.execute(
        "SELECT coalesce(sum(spend), 0)::DOUBLE, "
        "       coalesce(sum(attributed_revenue), 0)::DOUBLE "
        "FROM marketing.ad_spend_daily WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=days), sim_date],
    ).fetchone() or (0.0, 0.0)
    spend = float(row[0] or 0.0)
    revenue = float(row[1] or 0.0)
    return BlendedAttributedPerformance(
        spend=spend,
        attributed_revenue=revenue,
        roas=(revenue / spend if spend > 0 else None),
    )


def project_weekly_spend_scale(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    weekly_ceiling: float | None = None,
    monthly_capacity: float | None = None,
    scale_factor: float = SHADOW_SCALE_FACTOR,
    current_weekly_spend_by_channel: Mapping[str, float] | None = None,
) -> SpendScaleProjection | None:
    """Compare the standing weekly plan with a bounded scale candidate.

    The projection is deliberately side-effect free: parameter resolution uses
    ``persist=False``, no random stream is sampled, and no recommendation row is
    written.  The CEO envelope limits the candidate; team capacity is modeled
    as the same effectiveness haircut the live engine uses, not as a hard cap.
    """
    state = read_state(conn)
    if state is None:
        return None

    scale_factor = max(1.0, float(scale_factor))
    params_by_day = tuple(
        resolve_params(
            conn,
            sim_date + timedelta(days=offset),
            company_profile=state.company_profile,
            persist=False,
            include_private_events=False,
        )
        for offset in range(HORIZON_DAYS)
    )
    first = params_by_day[0]
    current_daily = (
        {
            channel: max(
                0.0,
                float(current_weekly_spend_by_channel.get(channel, 0.0))
                / HORIZON_DAYS,
            )
            for channel in PAID_CHANNELS
        }
        if current_weekly_spend_by_channel is not None
        else {
            channel: max(0.0, float(first.channel(channel).daily_spend))
            for channel in PAID_CHANNELS
        }
    )
    current_weekly = sum(current_daily.values()) * HORIZON_DAYS
    desired_weekly = current_weekly * scale_factor
    if weekly_ceiling is not None:
        desired_weekly = min(desired_weekly, max(0.0, float(weekly_ceiling)))
    candidate_weekly = max(current_weekly, desired_weekly)
    candidate_ratio = (
        candidate_weekly / current_weekly if current_weekly > 0 else 1.0
    )
    candidate_daily = {
        channel: amount * candidate_ratio
        for channel, amount in current_daily.items()
    }

    if current_weekly <= 0:
        constraint = "no_standing_paid_plan"
    elif candidate_weekly <= current_weekly:
        constraint = "ceo_envelope"
    elif candidate_weekly + 0.01 < current_weekly * scale_factor:
        constraint = "ceo_envelope"
    else:
        constraint = "shadow_scale_step"

    capacity = (
        max(0.0, float(monthly_capacity))
        if monthly_capacity is not None
        else _team_monthly_capacity(conn, first)
    )
    overflow_efficiency = first.backoffice.marketing_overflow_efficiency
    decays = {
        channel: first.channel(channel).adstock_decay
        for channel in PAID_CHANNELS
    }
    starting_carry = marketing_capacity.effective_adstock_carry(
        conn,
        start_date=sim_date - timedelta(days=30),
        end_date=sim_date,
        channel_decay=decays,
        overflow_efficiency=overflow_efficiency,
    )
    baseline_carry = {
        channel: float(starting_carry.get(channel, 0.0))
        for channel in PAID_CHANNELS
    }
    candidate_carry = dict(baseline_carry)

    tick = TickContext.load(
        conn,
        state.seed,
        state.company_profile,
    )
    average_order_value = _trailing_average_order_value(conn, sim_date)
    totals = {
        channel: {"sessions": 0.0, "orders": 0.0, "revenue": 0.0}
        for channel in PAID_CHANNELS
    }

    for offset, params in enumerate(params_by_day):
        day = sim_date + timedelta(days=offset)
        day_context = build_day_context(tick, day, params)
        day_context.refresh_allocations()
        catalog = catalog_state(day_context)
        aov = average_order_value or _catalog_order_value(params, catalog.avg_price)
        baseline_effective, _ = marketing_capacity.execute_spend(
            current_daily,
            monthly_capacity=capacity,
            overflow_efficiency=params.backoffice.marketing_overflow_efficiency,
        )
        candidate_effective, _ = marketing_capacity.execute_spend(
            candidate_daily,
            monthly_capacity=capacity,
            overflow_efficiency=params.backoffice.marketing_overflow_efficiency,
        )

        for channel in PAID_CHANNELS:
            channel_params = params.channel(channel)
            baseline_sessions = _expected_paid_sessions(
                params,
                day,
                channel,
                baseline_effective.get(channel, 0.0)
                + baseline_carry.get(channel, 0.0),
            )
            candidate_sessions = _expected_paid_sessions(
                params,
                day,
                channel,
                candidate_effective.get(channel, 0.0)
                + candidate_carry.get(channel, 0.0),
            )
            incremental_sessions = max(0.0, candidate_sessions - baseline_sessions)
            conversion_rate = _expected_conversion_rate(
                params,
                channel,
                stockout_share=catalog.stockout_share,
                avg_price=catalog.avg_price,
                reference_price=catalog.reference_price,
                avg_discount=catalog.avg_discount,
            )
            # Paid traffic creates acquisitions. Future repeat demand comes
            # from the retained customer base and is deliberately outside this
            # seven-day first-order projection.
            incremental_orders = (
                incremental_sessions
                * conversion_rate
                * channel_params.new_visitor_share
            )
            totals[channel]["sessions"] += incremental_sessions
            totals[channel]["orders"] += incremental_orders
            totals[channel]["revenue"] += incremental_orders * aov

            decay = max(0.0, min(1.0, float(channel_params.adstock_decay)))
            baseline_carry[channel] = decay * (
                baseline_carry.get(channel, 0.0)
                + baseline_effective.get(channel, 0.0)
            )
            candidate_carry[channel] = decay * (
                candidate_carry.get(channel, 0.0)
                + candidate_effective.get(channel, 0.0)
            )

    channels = []
    for channel in PAID_CHANNELS:
        current = current_daily[channel] * HORIZON_DAYS
        candidate = candidate_daily[channel] * HORIZON_DAYS
        incremental_spend = candidate - current
        result = totals[channel]
        channels.append(
            ChannelSpendProjection(
                channel=channel,
                current_weekly_spend=current,
                candidate_weekly_spend=candidate,
                modeled_incremental_sessions=result["sessions"],
                modeled_incremental_orders=result["orders"],
                modeled_incremental_revenue=result["revenue"],
                modeled_marginal_roas=(
                    result["revenue"] / incremental_spend
                    if incremental_spend > 0
                    else None
                ),
            )
        )

    additional_spend = candidate_weekly - current_weekly
    incremental_sessions = sum(row.modeled_incremental_sessions for row in channels)
    incremental_orders = sum(row.modeled_incremental_orders for row in channels)
    incremental_revenue = sum(row.modeled_incremental_revenue for row in channels)
    return SpendScaleProjection(
        sim_date=sim_date,
        horizon_days=HORIZON_DAYS,
        current_weekly_spend=current_weekly,
        candidate_weekly_spend=candidate_weekly,
        modeled_incremental_sessions=incremental_sessions,
        modeled_incremental_orders=incremental_orders,
        modeled_incremental_revenue=incremental_revenue,
        modeled_marginal_roas=(
            incremental_revenue / additional_spend
            if additional_spend > 0
            else None
        ),
        limiting_constraint=constraint,
        channels=tuple(channels),
    )


def _expected_paid_sessions(
    params: WorldParams,
    day: date,
    channel: str,
    effective_spend: float,
) -> float:
    channel_params = params.channel(channel)
    adjusted_spend = max(0.0, effective_spend) / max(
        0.2, channel_params.cpm_multiplier
    )
    saturation = max(1.0, channel_params.saturation_spend)
    response = (
        channel_params.base_sessions
        * channel_params.max_lift
        * adjusted_spend
        / (adjusted_spend + saturation)
        if adjusted_spend > 0
        else 0.0
    )
    return (
        (channel_params.base_sessions + response)
        * params.seasonality_index(day)
        * params.macro.consumer_spend_multiplier
        * params.dtc.demand_multiplier
        * channel_params.demand_multiplier
    )


def _expected_conversion_rate(
    params: WorldParams,
    channel: str,
    *,
    stockout_share: float,
    avg_price: float,
    reference_price: float,
    avg_discount: float,
) -> float:
    dtc = params.dtc
    price_index = max(0.2, min(3.0, avg_price / max(0.01, reference_price)))
    price_effect = price_index**dtc.price_elasticity
    promo_effect = 1.0 + dtc.promo_conversion_lift * avg_discount
    stockout_effect = max(0.05, 1.0 - dtc.stockout_drag * stockout_share)
    rate = (
        dtc.base_conversion
        * params.channel(channel).conversion_index
        * price_effect
        * promo_effect
        * stockout_effect
    )
    return max(dtc.conversion_floor, min(dtc.conversion_ceiling, rate))


def _trailing_average_order_value(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float | None:
    row = conn.execute(
        "SELECT sum(revenue)::DOUBLE / nullif(sum(orders), 0) "
        "FROM dtc.web_sessions_daily WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def _catalog_order_value(params: WorldParams, avg_price: float) -> float:
    return max(0.0, avg_price) * max(1.0, params.dtc.units_per_order_mean)


def _team_monthly_capacity(
    conn: duckdb.DuckDBPyConnection, params: WorldParams
) -> float:
    row = conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = 'DEPT-MARKETING'"
    ).fetchone()
    heads = int(row[0] or 0) if row else 0
    return heads * params.backoffice.marketing_spend_per_head_month


__all__ = [
    "AcquisitionPerformance",
    "BlendedAttributedPerformance",
    "ChannelSpendProjection",
    "SpendScaleProjection",
    "project_weekly_spend_scale",
    "trailing_acquisition_performance",
    "trailing_blended_attributed_performance",
]
