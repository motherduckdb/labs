"""What the forward projection reads out of the world before it can be drawn.

:mod:`engine.projection` is arithmetic: given an opening position, a set of
arrivals with dates, and a demand rate per day, it walks the curve. None of those
three come from nowhere. This module is the layer that goes and gets them — the
last published close, the open purchase orders still owed, Sales' channel
forecast apportioned onto SKUs, the safety stock in force, and the parameters of
the day — and it is kept apart from the walk for two reasons.

The first is testability: the projection model can be exercised with literal
numbers, and is, which is why the bucket arithmetic has tests that never open a
database. The second is that these readers each encode a rule about *which* row
in the warehouse is the honest one — yesterday's close rather than today's, the
latest forecast submission rather than the sum of its restatements, ordered units
rather than shipped ones — and those rules are about the world, not about the
curve.

Everything here is re-exported from :mod:`engine.projection`, which stays the one
import a planning surface needs.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Sequence

import duckdb

from agentic_company.engine.demand_signal import DEMAND_WINDOW_DAYS
from agentic_company.engine.params import WorldParams, default_params
from agentic_company.engine.simtime import days_in_month, month_start


def published_positions(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, dict[str, Any]]:
    """The last published close, per SKU.

    Agents decide before the day's physics runs, so yesterday's close is the
    freshest position that exists at decision time, and it is the same row the
    stock table and the release desk read.
    """
    rows = conn.execute(
        """
        SELECT sku, on_hand_units, allocated_units, days_of_supply,
               is_stocked_out, is_dead_stock, pallets_occupied
        FROM ops.inventory_snapshots
        WHERE sim_date = (
            SELECT max(sim_date) FROM ops.inventory_snapshots
            WHERE sim_date < ?
        )
        """,
        [sim_date],
    ).fetchall()
    return {
        str(row[0]): {
            "on_hand": float(row[1] or 0.0),
            "allocated": float(row[2] or 0.0),
            "days_of_supply": None if row[3] is None else float(row[3]),
            "is_stocked_out": bool(row[4]),
            "is_dead_stock": bool(row[5]),
            "pallets_occupied": float(row[6] or 0.0),
        }
        for row in rows
    }


def inbound_state_rows(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date | None = None,
) -> list[dict[str, Any]]:
    """Return receipt-adjusted open inbound at the physical-state grain.

    ``purchase_orders.qty`` is the original commitment, not what remains to
    arrive. For an in-transit PO the physical truth is the shipped quantity
    less receipts, split between containers that are still sailing and
    containers that have reached the dock but have not discharged.

    When ``sim_date`` is supplied, inbound units receive an expected
    *available* date by walking the existing receiving capacity in standing
    FIFO order from their arrival/ETA. This is a timing estimate for planning
    only; it does not alter the warehouse's receiving policy or slotting
    decisions.
    """
    raw = conn.execute(
        """
        WITH receipt_by_container AS (
            SELECT container_id,
                   sum(coalesce(qty_received, 0) + coalesce(qty_damaged, 0))::DOUBLE
                       AS received_units
            FROM ops.po_receipts
            WHERE container_id IS NOT NULL
            GROUP BY container_id
        ), inbound AS (
        SELECT p.po_id, p.sku, p.qty::DOUBLE AS ordered_units,
               p.freight_mode, p.expected_arrival_date,
               'in-production' AS physical_state,
               NULL::VARCHAR AS container_id,
               NULL::DOUBLE AS shipped_units,
               0.0::DOUBLE AS received_units,
               p.qty::DOUBLE AS remaining_units,
               NULL::DATE AS eta_date,
               NULL::DATE AS arrival_date,
               NULL::DATE AS discharge_date,
               NULL::INTEGER AS demurrage_days,
               NULL::DOUBLE AS demurrage_cost,
               NULL::VARCHAR AS container_status
        FROM ops.purchase_orders p
        WHERE p.status = 'in_production'
        UNION ALL
        SELECT p.po_id, p.sku, p.qty::DOUBLE AS ordered_units,
               p.freight_mode, p.expected_arrival_date,
               CASE
                   WHEN c.status = 'arrived' THEN 'arrived-undischarged'
                   WHEN c.status = 'in_transit' THEN 'in-transit'
                   ELSE 'discharged-awaiting-receipt'
               END AS physical_state,
               c.container_id,
               c.shipped_qty::DOUBLE AS shipped_units,
               coalesce(r.received_units, 0.0)::DOUBLE AS received_units,
               greatest(
                   c.shipped_qty::DOUBLE - coalesce(r.received_units, 0.0),
                   0.0
               )::DOUBLE AS remaining_units,
               c.eta_date, c.arrival_date, c.discharge_date,
               c.demurrage_days, c.demurrage_cost::DOUBLE, c.status
        FROM ops.purchase_orders p
        JOIN ops.inbound_containers c ON c.po_id = p.po_id
        LEFT JOIN receipt_by_container r USING (container_id)
        WHERE p.status = 'in_transit'
          AND greatest(
                  c.shipped_qty::DOUBLE - coalesce(r.received_units, 0.0),
                  0.0
              ) > 0
        )
        SELECT * FROM inbound
        ORDER BY coalesce(arrival_date, eta_date, expected_arrival_date),
                 container_id NULLS FIRST, po_id
        """
    ).fetchall()
    columns = [
        "po_id",
        "sku",
        "ordered_units",
        "freight_mode",
        "expected_arrival_date",
        "physical_state",
        "container_id",
        "shipped_units",
        "received_units",
        "remaining_units",
        "eta_date",
        "arrival_date",
        "discharge_date",
        "demurrage_days",
        "demurrage_cost",
        "container_status",
    ]
    result = [dict(zip(columns, row, strict=True)) for row in raw]
    for row in result:
        row["po_id"] = str(row["po_id"])
        row["sku"] = str(row["sku"])
        row["ordered_units"] = float(row["ordered_units"] or 0.0)
        row["shipped_units"] = float(row["shipped_units"] or 0.0)
        row["received_units"] = float(row["received_units"] or 0.0)
        row["remaining_units"] = float(row["remaining_units"] or 0.0)
        row["demurrage_days"] = int(row["demurrage_days"] or 0)
        row["demurrage_cost"] = float(row["demurrage_cost"] or 0.0)
        if row["physical_state"] == "in-production":
            row["expected_available_date"] = row["expected_arrival_date"]
        elif row["physical_state"] == "arrived-undischarged":
            row["expected_available_date"] = (
                row["arrival_date"]
                or row["eta_date"]
                or row["expected_arrival_date"]
            )
        elif row["physical_state"] == "discharged-awaiting-receipt":
            row["expected_available_date"] = (
                row["discharge_date"]
                or row["arrival_date"]
                or row["eta_date"]
                or row["expected_arrival_date"]
            )
        else:
            row["expected_available_date"] = (
                row["eta_date"]
                or row["arrival_date"]
                or row["expected_arrival_date"]
            )

    if sim_date is None:
        return result

    capacity_row = conn.execute(
        """
        SELECT units_receive_capacity
        FROM ops.warehouse_shifts
        WHERE sim_date < ?
        ORDER BY sim_date DESC
        LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    capacity = int(capacity_row[0] or 0) if capacity_row else 0
    if capacity <= 0:
        defaults = default_params(sim_date).warehouse
        capacity = int(
            defaults.heads_per_shift
            * defaults.receive_units_per_head_per_shift
            * defaults.receiving_share_of_labor
        )
    capacity = max(1, capacity)

    # All inbound units compete for the same daily receipt capacity. The
    # standing FIFO order is used as a deterministic estimate, not exposed as
    # a new warehouse lever. Future containers enter the calendar on ETA; a
    # future ETA that meets today's queue is therefore delayed to the first
    # open receiving day rather than being treated as immediately usable.
    daily_load: dict[date, float] = {}

    def gate_date(item: dict[str, Any]) -> date | None:
        if item["physical_state"] == "arrived-undischarged":
            return (
                item["arrival_date"]
                or item["discharge_date"]
                or item["eta_date"]
                or item["expected_arrival_date"]
            )
        if item["physical_state"] == "discharged-awaiting-receipt":
            return (
                item["discharge_date"]
                or item["arrival_date"]
                or item["eta_date"]
                or item["expected_arrival_date"]
            )
        return item["eta_date"] or item["expected_arrival_date"]

    def state_order(item: dict[str, Any]) -> tuple[int, date, str]:
        state_rank = {
            "arrived-undischarged": 0,
            "discharged-awaiting-receipt": 1,
            "in-transit": 2,
            "in-production": 3,
        }
        return (
            state_rank[str(item["physical_state"])],
            gate_date(item) or date.max,
            item["container_id"] or item["po_id"],
        )

    for row in sorted(result, key=state_order):
        units = max(0.0, float(row["remaining_units"]))
        earliest = gate_date(row)
        if units <= 0 or earliest is None:
            continue
        cursor = max(sim_date, earliest)
        remaining = units
        last_receipt_day = cursor
        while remaining > 0:
            used = daily_load.get(cursor, 0.0)
            available = max(0.0, float(capacity) - used)
            if available <= 0:
                cursor += timedelta(days=1)
                continue
            received = min(remaining, available)
            daily_load[cursor] = used + received
            remaining -= received
            last_receipt_day = cursor
            if remaining > 0:
                cursor += timedelta(days=1)
        row["expected_available_date"] = last_receipt_day
    return result


def open_po_arrivals(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date | None = None,
) -> dict[str, list[tuple[date | None, float]]]:
    """Remaining units per open purchase order, keyed by SKU, with its date.

    The per-order form of the on-order total ``engine.inventory`` publishes into
    ``ops.inventory_snapshots``: an in-production order still owes its whole
    quantity, and one in transit owes what shipped less what has been received.
    An in-transit order with no container on file owes nothing, exactly as the
    snapshot's total has it — there is no shipment to land.
    """
    arrivals: dict[str, list[tuple[date | None, float]]] = {}
    for row in inbound_state_rows(conn, sim_date):
        units = float(row["remaining_units"] or 0.0)
        if units <= 0:
            continue
        arrivals.setdefault(str(row["sku"]), []).append(
            (row["expected_available_date"], units)
        )
    return arrivals


def latest_forecast_by_sku(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    months: Sequence[date],
) -> list[dict[str, Any]]:
    """Return direct SKU forecasts without summing their restatements.

    A forecast row is a version of a claim, not an additive demand event. The
    latest row for each SKU/month/author/channel is the one a planning surface
    can act on; separate authors or channels remain separate claims and are
    summed only after each claim has been de-duplicated.
    """
    wanted = sorted({month_start(month) for month in months})
    if not wanted:
        return []
    placeholders = ", ".join("?" for _ in wanted)
    return [
        {
            "sku": row[0],
            "forecast_month": row[1],
            "forecast_units": int(row[2] or 0),
        }
        for row in conn.execute(
            f"""
            WITH ranked AS (
                SELECT sku, forecast_month, forecast_units,
                       row_number() OVER (
                           PARTITION BY sku, forecast_month, author_role,
                                        coalesce(channel, '')
                           ORDER BY sim_date DESC, forecast_id DESC
                       ) AS recency
                FROM comms.forecasts
                WHERE sku IS NOT NULL
                  AND sim_date <= ?
                  AND forecast_month IN ({placeholders})
            )
            SELECT sku, forecast_month, sum(forecast_units)::BIGINT AS forecast_units
            FROM ranked
            WHERE recency = 1
            GROUP BY sku, forecast_month
            ORDER BY forecast_month, sku
            """,
            [sim_date, *wanted],
        ).fetchall()
    ]


def sales_forecast_by_sku(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    months: Sequence[date],
) -> dict[str, dict[date, float]]:
    """Sales' channel forecast for each month, apportioned across SKUs.

    Sales owns volume by channel; Product owns the SKU mix. That division is the
    whole rule: the channel total Sales committed to is split across the SKUs in
    proportion to the units each is expected to do, so a forecast that doubles
    wholesale doubles every wholesale SKU's projected draw-down without inventing
    a per-SKU opinion Sales never expressed.

    Expected units come from Product where Product has said, and from history
    otherwise. A SKU Product forecast for a month is weighted on that number —
    which is what makes a scheduled launch buildable, since a SKU that has never
    sold has no history to take a share on and would otherwise be planned at zero
    in the month it goes on sale. A month Product filed at zero counts as having
    been said too: the SKU comes off its history and takes none of the split.
    Every other SKU is weighted on its own trailing orders in that channel.

    A SKU nobody can sell in a month takes none of it. Weighting on raw trailing
    orders alone left a SKU discontinued yesterday consuming its full share of
    the plan for another four weeks, which is inventory bought for a shelf the
    catalog has closed.

    A channel with no trailing orders falls back to the company-wide mix; with
    no expected units at all in a month, nothing is apportioned for it and the
    projection stays on the trailing rate.

    Only the latest submission for each channel and month counts, on both sides.
    Sales and Product both re-forecast the same month every cadence as their
    horizon rolls forward, and summing the resubmissions would multiply the plan
    by the number of times it was restated.
    """
    wanted = sorted({month_start(month) for month in months})
    if not wanted:
        return {}
    placeholders = ", ".join("?" for _ in wanted)
    rows = conn.execute(
        f"""
        WITH ranked AS (
            SELECT lower(trim(channel)) AS channel, forecast_month,
                   forecast_units,
                   row_number() OVER (
                       PARTITION BY lower(trim(channel)), forecast_month
                       ORDER BY sim_date DESC, forecast_id DESC
                   ) AS recency
            FROM comms.forecasts
            WHERE author_role = 'sales'
              AND channel IS NOT NULL
              AND sku IS NULL
              AND sim_date <= ?
              AND forecast_month IN ({placeholders})
        )
        SELECT channel, forecast_month, sum(forecast_units)::DOUBLE AS units
        FROM ranked WHERE recency = 1
        GROUP BY channel, forecast_month
        """,
        [sim_date, *wanted],
    ).fetchall()
    if not rows:
        return {}
    trailing = _trailing_channel_units(conn, sim_date)
    planned = _product_daily_plan(conn, sim_date, wanted)
    sellable = _sellable_by_month(conn, wanted)
    apportioned: dict[str, dict[date, float]] = {}
    for channel, forecast_month, units in rows:
        month = month_start(forecast_month)
        weights = _expected_daily_units(
            trailing.get(str(channel)) or trailing.get("total") or {},
            planned.get(month) or {},
            sellable.get(month) or frozenset(),
        )
        basis = sum(weights.values())
        if basis <= 0:
            continue
        for sku, weight in weights.items():
            per_sku = apportioned.setdefault(sku, {})
            per_sku[month] = (
                per_sku.get(month, 0.0) + float(units) * weight / basis
            )
    return apportioned


def _expected_daily_units(
    trailing_units: dict[str, float],
    planned_daily: dict[str, float],
    sellable: frozenset[str],
) -> dict[str, float]:
    """Units per day each sellable SKU is expected to do, for the weighting.

    Per day rather than per period because the two sources are measured over
    different spans — a trailing window against a calendar month — and comparing
    them raw would give a SKU weight for the length of its own yardstick.
    """
    expected = {
        sku: units / DEMAND_WINDOW_DAYS
        for sku, units in trailing_units.items()
        if units > 0 and sku in sellable and sku not in planned_daily
    }
    # Product's own number replaces the run rate rather than adding to it: the
    # split is a claim about mix, and Sales already owns the volume being split.
    # Replaced on the strength of having been filed at all, which is why the
    # history goes out by key and not by magnitude: a SKU Product has forecast at
    # zero has been decided about, and leaving it on its run rate would keep
    # buying for a month its own planner called off.
    # Including the zero-valued entries is what makes the by-key claim true:
    # the SKU stays in the weighting at weight zero, so it appears in the
    # apportioned plan as an explicit zero instead of vanishing — and a missing
    # key downstream means "no forecast filed", which restores the run rate.
    expected.update(
        {
            sku: units
            for sku, units in planned_daily.items()
            if sku in sellable
        }
    )
    return expected


def _trailing_channel_units(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    days: int = DEMAND_WINDOW_DAYS,
) -> dict[str, dict[str, float]]:
    """Trailing ordered units by SKU for each channel, plus a company total.

    Ordered units, not shipped ones, and the same window as
    :func:`engine.demand_signal.trailing_daily_demand`: a stockout censors
    shipments, so a mix measured on them would quietly shift a forecast away
    from the SKU that ran out.
    """
    start = sim_date - timedelta(days=days)
    rows = conn.execute(
        """
        SELECT channel, sku, sum(units)::DOUBLE AS units FROM (
            SELECT 'dtc' AS channel, sku, sum(qty) AS units
            FROM dtc.order_items
            WHERE sim_date > ? AND sim_date <= ?
            GROUP BY sku
            UNION ALL
            SELECT 'wholesale' AS channel, sku, sum(qty) AS units
            FROM wholesale.wholesale_order_items
            WHERE sim_date > ? AND sim_date <= ?
            GROUP BY sku
        ) GROUP BY channel, sku
        """,
        [start, sim_date, start, sim_date],
    ).fetchall()
    units: dict[str, dict[str, float]] = {}
    for channel, sku, amount in rows:
        value = float(amount or 0.0)
        if value <= 0:
            continue
        units.setdefault(str(channel), {})[str(sku)] = value
        total = units.setdefault("total", {})
        total[str(sku)] = total.get(str(sku), 0.0) + value
    return units


def _product_daily_plan(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    months: Sequence[date],
) -> dict[date, dict[str, float]]:
    """Product's per-SKU monthly forecast, as units per day of that month.

    A month Product filed at zero is kept, at zero: the caller weights the mix on
    presence, so dropping the row would put the SKU back on the history the
    forecast was filed to replace. A negative number is not a plan anyone can buy
    against and is floored, keeping the decision without the arithmetic.
    """
    if not months:
        return {}
    placeholders = ", ".join("?" for _ in months)
    rows = conn.execute(
        f"""
        WITH ranked AS (
            SELECT sku, forecast_month, forecast_units,
                   row_number() OVER (
                       PARTITION BY sku, forecast_month, coalesce(channel, '')
                       ORDER BY sim_date DESC, forecast_id DESC
                   ) AS recency
            FROM comms.forecasts
            WHERE author_role = 'product'
              AND sku IS NOT NULL
              AND sim_date <= ?
              AND forecast_month IN ({placeholders})
        )
        SELECT sku, forecast_month, sum(forecast_units)::DOUBLE AS units
        FROM ranked WHERE recency = 1
        GROUP BY sku, forecast_month
        """,
        [sim_date, *months],
    ).fetchall()
    plan: dict[date, dict[str, float]] = {}
    for sku, forecast_month, units in rows:
        month = month_start(forecast_month)
        value = max(0.0, float(units or 0.0))
        plan.setdefault(month, {})[str(sku)] = value / days_in_month(month)
    return plan


def _sellable_by_month(
    conn: duckdb.DuckDBPyConnection,
    months: Sequence[date],
) -> dict[date, frozenset[str]]:
    """Which SKUs the catalog allows to be sold at some point in each month.

    The same three conditions :meth:`engine.context.SkuInfo.sellable_on` applies
    to a day, asked of a month: a launch dated inside it counts, and so does a
    discontinuation, because part of a month is enough to carry demand.
    """
    rows = conn.execute(
        """
        SELECT sku, coalesce(is_active, true), launch_date, discontinued_date
        FROM catalog.skus
        """
    ).fetchall()
    by_month: dict[date, frozenset[str]] = {}
    for month in months:
        end = month_start(month) + timedelta(days=days_in_month(month) - 1)
        by_month[month_start(month)] = frozenset(
            str(sku)
            for sku, is_active, launch_date, discontinued_date in rows
            if is_active
            and (launch_date is None or launch_date <= end)
            and (discontinued_date is None or discontinued_date >= month)
        )
    return by_month


def safety_stock_by_sku(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    params: WorldParams,
) -> dict[str, float]:
    """The safety stock in force per SKU.

    The standing lever, which is the derived baseline the planner's last cadence
    persisted. Before any planner has run there is no lever, so the derived
    formula is asked directly rather than defaulting the whole company to zero
    and reporting every SKU as comfortable.
    """
    lever = dict(params.supply.safety_stock_units_by_sku)
    if lever:
        return {sku: float(value) for sku, value in lever.items()}
    from agentic_company.agents import operating_policy

    return {
        sku: float(policy.safety_stock_units)
        for sku, policy in operating_policy.reorder_policy_formula(
            conn, sim_date
        ).items()
    }


def params_from_snapshot(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> WorldParams:
    """The day's resolved parameters, as the agent layer is allowed to read them.

    :func:`engine.params.resolve_params` derives the numbers by walking marketing
    campaigns and the DM's ground-truth event log. A department briefing may read
    neither — the shocks in `ground_truth.dm_events` are the ones it is supposed
    to discover from their effects. The persisted snapshot carries the same
    resolved values and is already inside every role's purview, so the grid reads
    that instead. Paths the current model no longer defines are skipped.
    """
    params = default_params(sim_date)
    rows = conn.execute(
        "SELECT param_path, value, value_text FROM ground_truth.params_daily "
        "WHERE sim_date = (SELECT max(sim_date) FROM ground_truth.params_daily "
        "                  WHERE sim_date < ?)",
        [sim_date],
    ).fetchall()
    for path, value, value_text in rows:
        try:
            params.apply(str(path), _snapshot_value(value, value_text), "set")
        except KeyError:
            continue
    return params


def _snapshot_value(value: float | None, value_text: str | None) -> Any:
    """Undo the widening `_persist_params` applies to fit two typed columns.

    Booleans are written to both columns and lists are JSON in the text one, so
    the numeric column alone would restore a bool as 1.0 and a weekday vector as
    a string. The text column decides whenever it carries either shape.
    """
    if value_text is not None:
        text = str(value_text)
        if text in ("True", "False"):
            return text == "True"
        if text[:1] in "[{":
            try:
                return json.loads(text)
            except ValueError:
                pass
        if value is None:
            return text
    return value



__all__ = [
    "inbound_state_rows",
    "latest_forecast_by_sku",
    "open_po_arrivals",
    "params_from_snapshot",
    "published_positions",
    "safety_stock_by_sku",
    "sales_forecast_by_sku",
]
