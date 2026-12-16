"""The demand rate inventory policy plans against.

Two properties matter and are easy to get wrong.

*Uncensored.* Wholesale demand is what retailers ordered, not what the company
managed to ship. Measuring shipments makes a stockout look like a drop in
demand, which lowers the reorder point, which deepens the stockout: the company
settles into a low-inventory, low-fill equilibrium and the policy never asks for
the inventory that would end it.

*Forward.* A reorder point is a bet about the demand that arrives while a
replenishment is in the pipeline, and this world has a Q4 ramp worth roughly
1.75x average over a month. A trailing rate applied to a 100-day horizon buys
Christmas stock in December, when it is already too late for a 90-day ocean
lead time. :func:`seasonal_lookahead` restates a trailing rate as the average
rate expected across the horizon being covered.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Sequence

import duckdb

from agentic_company.engine.params import WorldParams

DEMAND_WINDOW_DAYS = 28

# A trailing window and a coverage horizon can legitimately sit on opposite
# sides of the annual peak, but no plausible seasonal curve justifies more than
# a factor of two in either direction. The clamp keeps a short or unusual
# trailing window from turning into an extreme buy.
MIN_LOOKAHEAD = 0.6
MAX_LOOKAHEAD = 2.0


def _demand_sql(with_sku_filter: bool) -> str:
    sku_predicate = "AND sku = ?" if with_sku_filter else ""
    return f"""
        SELECT sku, sum(units) / ? AS rate FROM (
            SELECT sku, sum(qty) AS units FROM dtc.order_items
            WHERE sim_date > ? AND sim_date <= ? {sku_predicate}
            GROUP BY sku
            UNION ALL
            SELECT sku, sum(qty) AS units
            FROM wholesale.wholesale_order_items
            WHERE sim_date > ? AND sim_date <= ? {sku_predicate}
            GROUP BY sku
        ) GROUP BY sku
    """


def trailing_daily_demand(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    days: int = DEMAND_WINDOW_DAYS,
    sku: str | None = None,
) -> dict[str, float]:
    """Daily units demanded per SKU across the trailing window."""
    start = sim_date - timedelta(days=days)
    params: list[object] = [float(days), start, sim_date]
    if sku is not None:
        params.append(sku)
    params += [start, sim_date]
    if sku is not None:
        params.append(sku)
    rows = conn.execute(_demand_sql(sku is not None), params).fetchall()
    return {row[0]: float(row[1] or 0.0) for row in rows}


def seasonal_window_factor(
    params: WorldParams,
    sim_date: date,
    start: date,
    end: date,
    *,
    trailing_days: int = DEMAND_WINDOW_DAYS,
) -> float:
    """Restate a trailing demand rate into the window ``[start, end)``.

    The general form of :func:`seasonal_lookahead`: a trailing rate measured
    across the window ending at ``sim_date`` is scaled by the ratio of average
    seasonality in the target window to average seasonality in the window the
    rate was measured over. A forward projection needs this per bucket, because
    a bucket eight months out sits in a different season than the coverage
    horizon starting today, and applying one whole-horizon factor to every
    bucket would flatten the Q4 ramp the projection exists to expose.

    The same clamp applies: a trailing window and a target window can sit on
    opposite sides of the annual peak, but no plausible seasonal curve justifies
    more than a factor of two either way.
    """
    horizon = (end - start).days
    if horizon <= 0:
        return 1.0
    return seasonal_factor_for_days(
        params,
        sim_date,
        [start + timedelta(days=offset) for offset in range(horizon)],
        trailing_days=trailing_days,
    )


def seasonal_factor_for_days(
    params: WorldParams,
    sim_date: date,
    days: Sequence[date],
    *,
    trailing_days: int = DEMAND_WINDOW_DAYS,
) -> float:
    """Restate a trailing demand rate into an arbitrary set of days.

    :func:`seasonal_window_factor` for callers whose days are not a contiguous
    window. A bucket can be part forecast and part fallback — a week straddling
    a month boundary where only one of the two months was forecast — and the
    fallback covers only the uncovered days. Averaging the season over the whole
    bucket would price those days with the season of days the fallback never
    fills, which around a seasonal boundary is the difference the projection
    exists to show.
    """
    if not days or trailing_days <= 0:
        return 1.0
    forward = sum(params.seasonality_index(day) for day in days) / len(days)
    trailing = sum(
        params.seasonality_index(sim_date - timedelta(days=offset))
        for offset in range(trailing_days)
    ) / trailing_days
    if trailing <= 0:
        return 1.0
    return min(MAX_LOOKAHEAD, max(MIN_LOOKAHEAD, forward / trailing))


def seasonal_lookahead(
    params: WorldParams,
    sim_date: date,
    horizon_days: float,
    *,
    trailing_days: int = DEMAND_WINDOW_DAYS,
) -> float:
    """Scale a trailing demand rate into the horizon it has to cover."""
    horizon = int(round(horizon_days))
    if horizon <= 0:
        return 1.0
    start = sim_date + timedelta(days=1)
    return seasonal_window_factor(
        params,
        sim_date,
        start,
        start + timedelta(days=horizon),
        trailing_days=trailing_days,
    )


__all__ = [
    "DEMAND_WINDOW_DAYS",
    "MAX_LOOKAHEAD",
    "MIN_LOOKAHEAD",
    "seasonal_factor_for_days",
    "seasonal_lookahead",
    "seasonal_window_factor",
    "trailing_daily_demand",
]
