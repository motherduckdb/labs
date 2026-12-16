"""Whether a purchase lands while the demand for it is still there.

These are the release gate's timing questions, kept apart from its money ones.
Both read demand and forecast history only: a buy is refused for arriving too
late, or funded as a stockout recovery, on the evidence of what customers
actually ordered rather than on anything the purchase itself asserts.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta
from typing import Any

import duckdb

# Units of trailing 28-day demand below which a stockout is noise rather than a
# material commercial event.
MATERIAL_STOCKOUT_DEMAND_UNITS = 100


def is_material_stockout(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    sku: str,
) -> bool:
    row = conn.execute(
        """
        WITH latest AS (
          SELECT max(sim_date) AS sim_date
          FROM ops.inventory_snapshots
          WHERE sim_date < ?
        ), demand AS (
          SELECT coalesce(sum(units), 0)::BIGINT AS units FROM (
            SELECT qty AS units FROM dtc.order_items
            WHERE sku = ? AND sim_date >= ? AND sim_date < ?
            UNION ALL
            SELECT qty AS units FROM wholesale.wholesale_order_items
            WHERE sku = ? AND sim_date >= ? AND sim_date < ?
          )
        )
        SELECT coalesce(i.is_stocked_out, false), d.units
        FROM latest l
        LEFT JOIN ops.inventory_snapshots i
          ON i.sim_date = l.sim_date AND i.sku = ?
        CROSS JOIN demand d
        """,
        [
            sim_date,
            sku,
            sim_date - timedelta(days=28),
            sim_date,
            sku,
            sim_date - timedelta(days=28),
            sim_date,
            sku,
        ],
    ).fetchone()
    return bool(
        row
        and row[0]
        and int(row[1] or 0) >= MATERIAL_STOCKOUT_DEMAND_UNITS
    )


def arrival_window(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    sku: str,
    qty: int,
    expected_arrival: date,
) -> dict[str, Any]:
    arrival_month = expected_arrival.replace(day=1)
    forecast_date_row = conn.execute(
        "SELECT sim_date FROM comms.forecasts "
        "WHERE sku = ? AND forecast_month = ? AND sim_date <= ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sku, arrival_month, sim_date],
    ).fetchone()
    forecast_date = forecast_date_row[0] if forecast_date_row else None
    monthly_forecast = 0.0
    if forecast_date is not None:
        forecast = conn.execute(
            "SELECT coalesce(sum(forecast_units), 0)::DOUBLE "
            "FROM comms.forecasts "
            "WHERE sku = ? AND forecast_month = ? AND sim_date = ?",
            [sku, arrival_month, forecast_date],
        ).fetchone()
        monthly_forecast = float(forecast[0] or 0.0)
    forecast_weekly = (
        monthly_forecast
        / monthrange(arrival_month.year, arrival_month.month)[1]
        * 7.0
    )
    peak = conn.execute(
        """
        SELECT coalesce(max(units), 0)::DOUBLE FROM (
          SELECT date_trunc('week', sim_date) AS week_start, sum(qty) AS units
          FROM (
            SELECT sim_date, qty FROM dtc.order_items
            WHERE sku = ? AND sim_date >= ? AND sim_date < ?
            UNION ALL
            SELECT sim_date, qty_shipped AS qty
            FROM wholesale.wholesale_shipments
            WHERE sku = ? AND sim_date >= ? AND sim_date < ?
          )
          GROUP BY week_start
        )
        """,
        [
            sku,
            sim_date - timedelta(days=84),
            sim_date,
            sku,
            sim_date - timedelta(days=84),
            sim_date,
        ],
    ).fetchone()
    trailing_peak_weekly = float(peak[0] or 0.0)
    return {
        "projected_arrival_date": str(expected_arrival),
        "forecast_weekly_demand_at_arrival": round(forecast_weekly, 2),
        "trailing_peak_weekly_demand": round(trailing_peak_weekly, 2),
        "weeks_of_supply_at_arrival": (
            round(qty / forecast_weekly, 2)
            if forecast_weekly > 0
            else None
        ),
        "arrives_after_window": (
            monthly_forecast > 0
            and trailing_peak_weekly > 0
            and forecast_weekly < 0.5 * trailing_peak_weekly
        ),
    }


__all__ = [
    "MATERIAL_STOCKOUT_DEMAND_UNITS",
    "arrival_window",
    "is_material_stockout",
]
