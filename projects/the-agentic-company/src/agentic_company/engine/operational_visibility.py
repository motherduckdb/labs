"""Shared, replayable operating-risk facts used by engine and briefings.

These calculations deliberately live outside the dashboard templates.  The
daily tables and the agent-facing views must be projections of the same facts,
not separate SQL interpretations that can drift during a long simulation.
"""

from __future__ import annotations

from datetime import date
from typing import Mapping

import duckdb

from agentic_company.engine.params import WorldParams

# The one definition of "this wholesale order is still live". Booked demand
# stays open until it ships or is cancelled, and every reader — backlog splits,
# demand evidence, liquidation reserves — must agree on that boundary or a
# stock-blocked order can be simultaneously "demand" to one policy and
# "nothing" to another.
OPEN_WHOLESALE_STATUSES = ("pending", "partially_shipped", "open", "partial")

_OPEN_WHOLESALE_STATUS_SQL = ", ".join(
    f"'{status}'" for status in OPEN_WHOLESALE_STATUSES
)

# Open units are measured on order line items, never the order header: a
# multi-line order's header row carries the first line's SKU with the whole
# order's quantity, which would credit one SKU with another's demand and
# leave the others unprotected.
_OPEN_WHOLESALE_UNITS_SQL = f"""
        SELECT items.sku,
               sum(greatest(
                   items.ordered_units - coalesce(shipped.shipped_units, 0), 0
               ))::BIGINT AS demand_units
        FROM (
            SELECT i.wholesale_order_id, i.sku, sum(i.qty) AS ordered_units
            FROM wholesale.wholesale_order_items i
            JOIN wholesale.wholesale_orders o
              ON o.wholesale_order_id = i.wholesale_order_id
            WHERE o.status IN ({_OPEN_WHOLESALE_STATUS_SQL})
            GROUP BY i.wholesale_order_id, i.sku
        ) items
        LEFT JOIN (
            SELECT wholesale_order_id, sku,
                   sum(qty_shipped) AS shipped_units
            FROM wholesale.wholesale_shipments
            GROUP BY wholesale_order_id, sku
        ) shipped USING (wholesale_order_id, sku)
        GROUP BY items.sku
"""


def open_wholesale_units_by_sku(
    conn: duckdb.DuckDBPyConnection,
) -> dict[str, int]:
    """Booked wholesale units not yet shipped, per SKU."""
    rows = conn.execute(_OPEN_WHOLESALE_UNITS_SQL).fetchall()
    return {str(sku): max(0, int(units or 0)) for sku, units in rows}


def inbound_pipeline_units_by_sku(
    conn: duckdb.DuckDBPyConnection,
) -> dict[str, int]:
    """Units on open purchase orders that will still arrive, per SKU.

    Full quantity while in production, shipped-less-received while on the
    water — the same arithmetic the engine's stock projection uses, kept here
    so the liquidation gate and the briefing envelope cannot disagree about
    whether a SKU's pipeline is open.
    """
    rows = conn.execute(
        """
        SELECT sku, sum(units) FROM (
            SELECT p.sku, p.qty AS units
            FROM ops.purchase_orders p
            WHERE p.status = 'in_production'
            UNION ALL
            SELECT p.sku,
                   greatest(coalesce(sum(c.shipped_qty), 0)
                   - coalesce((SELECT sum(r.qty_received + r.qty_damaged)
                               FROM ops.po_receipts r
                               WHERE r.po_id = p.po_id), 0), 0)
            FROM ops.purchase_orders p
            JOIN ops.inbound_containers c ON c.po_id = p.po_id
            WHERE p.status = 'in_transit'
            GROUP BY p.sku, p.po_id
        ) GROUP BY sku
        """
    ).fetchall()
    return {str(sku): max(0, int(units or 0)) for sku, units in rows}


def demand_evidence_daily_floor(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    params: WorldParams,
    *,
    open_units: Mapping[str, int] | None = None,
) -> dict[str, float]:
    """The daily rate a SKU demonstrably still sells at, per SKU.

    Trailing ordered units are the primary demand signal, but they go dark in
    two situations that are not demand deaths: a retailer with a large open
    order books nothing more until it ships or cancels, and a line review can
    zero a placement's negotiated weekly target without touching its doors.
    Both leave hard evidence behind — the open order itself, and the placed
    shelf — so any policy about to treat a SKU as unsellable must first raise
    its demand estimate to what that evidence supports:

    * open unshipped wholesale units, amortized over the shelf-cover horizon
      the retailer sized the order for (``target_weeks_of_supply``);
    * the active placements' weekly commitment, taking each placement at the
      larger of its negotiated target and the door-formula prime so a zeroed
      target cannot zero the floor.
    """
    wp = params.wholesale
    horizon_days = max(1.0, wp.target_weeks_of_supply * 7.0)
    if open_units is None:
        open_units = open_wholesale_units_by_sku(conn)
    floor = {sku: units / horizon_days for sku, units in open_units.items()}
    placement_rows = conn.execute(
        """
        SELECT pl.sku,
               sum(greatest(coalesce(pl.weekly_sellthrough_target, 0),
                            coalesce(pl.doors, 0) * ?)) / 7.0
        FROM wholesale.placements pl
        JOIN wholesale.retail_accounts a ON a.account_id = pl.account_id
        WHERE coalesce(pl.status, 'active') = 'active'
          AND (pl.start_date IS NULL OR pl.start_date <= ?)
          AND (pl.end_date IS NULL OR pl.end_date >= ?)
          AND coalesce(a.status, 'active') = 'active'
        GROUP BY pl.sku
        """,
        [wp.base_weekly_sellthrough_per_door, sim_date, sim_date],
    ).fetchall()
    for sku, rate in placement_rows:
        rate = float(rate or 0.0)
        if rate > floor.get(str(sku), 0.0):
            floor[str(sku)] = rate
    return floor


def warehouse_backlog(
    conn: duckdb.DuckDBPyConnection,
    on_hand: Mapping[str, int],
) -> tuple[int, int]:
    """Split open wholesale demand into labor-actionable and stock-blocked units.

    A reserved unit can be picked only while physical stock still supports it.
    Open demand beyond that executable reservation is stock-blocked: adding a
    shift cannot ship it.  Computing at SKU grain prevents surplus stock for one
    item from making another item's backlog look executable.
    """
    by_sku = warehouse_backlog_by_sku(conn, on_hand)
    return (
        sum(row["executable_units"] for row in by_sku.values()),
        sum(row["stock_blocked_units"] for row in by_sku.values()),
    )


def warehouse_backlog_by_sku(
    conn: duckdb.DuckDBPyConnection,
    on_hand: Mapping[str, int],
) -> dict[str, dict[str, int]]:
    """Return the same executable/blocked split at SKU grain.

    The warehouse close stores company totals, but Supply needs to know which
    SKU is actually blocking a wholesale commitment. Gross on-hand is reduced
    by reservations for other channels before wholesale reservations are
    treated as executable. Keeping the calculation here means the engine,
    Warehouse briefing, and Supply briefing all use the same active-order and
    reservation definition.
    """
    by_sku = conn.execute(
        f"""
        WITH demand AS (
            {_OPEN_WHOLESALE_UNITS_SQL}
        ), reserved AS (
            SELECT sku, sum(qty)::BIGINT AS reserved_units
            FROM ops.order_allocations
            WHERE channel = 'wholesale' AND status = 'reserved'
            GROUP BY sku
        ), other_allocated AS (
            SELECT sku, sum(qty)::BIGINT AS units
            FROM ops.order_allocations
            WHERE coalesce(channel, '') <> 'wholesale' AND status = 'reserved'
            GROUP BY sku
        )
        SELECT d.sku, d.demand_units,
               coalesce(r.reserved_units, 0)::BIGINT AS reserved_units,
               coalesce(o.units, 0)::BIGINT AS other_allocated_units
        FROM demand d
        LEFT JOIN reserved r USING (sku)
        LEFT JOIN other_allocated o USING (sku)
        """
    ).fetchall()
    result: dict[str, dict[str, int]] = {}
    for sku, demand_units, reserved_units, other_allocated_units in by_sku:
        demand = max(0, int(demand_units or 0))
        wholesale_capacity = max(
            0,
            int(on_hand.get(str(sku), 0)) - int(other_allocated_units or 0),
        )
        backed_reservations = min(
            demand,
            max(0, int(reserved_units or 0)),
            wholesale_capacity,
        )
        result[str(sku)] = {
            "demand_units": demand,
            "reserved_units": max(0, int(reserved_units or 0)),
            "executable_units": backed_reservations,
            "stock_blocked_units": demand - backed_reservations,
        }
    return result


def write_supplier_risk_daily(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Materialize supplier concentration, schedule, and qualification risk."""
    conn.execute("DELETE FROM ops.supplier_risk_daily WHERE sim_date = ?", [sim_date])
    conn.execute(
        """
        INSERT INTO ops.supplier_risk_daily (
            sim_date, supplier_id, volume_share, open_po_count, open_po_value,
            slip_events_60d, avg_slip_days, payment_standing, credit_hold,
            qualified_skus, single_sourced_skus
        )
        WITH trailing_volume AS (
            SELECT supplier_id, coalesce(sum(qty), 0)::DOUBLE AS units
            FROM ops.purchase_orders
            WHERE order_date > ? - INTERVAL 90 DAY AND order_date <= ?
            GROUP BY supplier_id
        ), total_volume AS (
            SELECT coalesce(sum(units), 0)::DOUBLE AS units
            FROM trailing_volume
        ), open_pos AS (
            SELECT supplier_id, count(*)::BIGINT AS po_count,
                   coalesce(sum(coalesce(total_cost, 0)
                                + coalesce(freight_cost, 0)), 0)::DOUBLE AS value
            FROM ops.purchase_orders
            WHERE status IN ('in_production', 'in_transit')
            GROUP BY supplier_id
        ), slips AS (
            SELECT actor_id AS supplier_id, count(*)::BIGINT AS events,
                   avg(date_diff(
                       'day',
                       try_cast(json_extract_string(
                           detail, '$.prior_arrival_date') AS DATE),
                       try_cast(json_extract_string(
                           detail, '$.new_arrival_date') AS DATE)
                   ))::DOUBLE AS avg_days
            FROM workflow.events
            WHERE workflow = 'procure_to_pay'
              AND event_type = 'supplier_schedule_changed'
              AND reason_code = 'supplier_delay'
              AND sim_date > ? - INTERVAL 60 DAY AND sim_date <= ?
            GROUP BY actor_id
        ), qualified AS (
            SELECT supplier_id, count(DISTINCT sku)::BIGINT AS skus
            FROM catalog.sku_supplier_terms
            WHERE status = 'active' AND effective_date <= ?
            GROUP BY supplier_id
        ), active_sources AS (
            SELECT sku, primary_supplier_id AS supplier_id
            FROM catalog.skus
            WHERE coalesce(is_active, true)
              AND primary_supplier_id IS NOT NULL
            UNION
            SELECT t.sku, t.supplier_id
            FROM catalog.sku_supplier_terms t
            JOIN catalog.skus s USING (sku)
            WHERE t.status = 'active' AND t.effective_date <= ?
              AND coalesce(s.is_active, true)
        ), single_source AS (
            SELECT min(supplier_id) AS supplier_id, sku
            FROM active_sources
            GROUP BY sku
            HAVING count(DISTINCT supplier_id) = 1
        ), single_counts AS (
            SELECT supplier_id, count(*)::BIGINT AS skus
            FROM single_source GROUP BY supplier_id
        )
        SELECT ? AS sim_date, s.supplier_id,
               CASE WHEN total.units > 0
                    THEN coalesce(v.units, 0) / total.units ELSE 0 END,
               coalesce(p.po_count, 0), coalesce(p.value, 0),
               coalesce(sl.events, 0), coalesce(sl.avg_days, 0),
               coalesce(s.payment_standing, 1.0),
               coalesce(s.credit_hold, false),
               coalesce(q.skus, 0), coalesce(sc.skus, 0)
        FROM catalog.suppliers s
        CROSS JOIN total_volume total
        LEFT JOIN trailing_volume v USING (supplier_id)
        LEFT JOIN open_pos p USING (supplier_id)
        LEFT JOIN slips sl USING (supplier_id)
        LEFT JOIN qualified q USING (supplier_id)
        LEFT JOIN single_counts sc USING (supplier_id)
        WHERE coalesce(s.is_active, true)
        ORDER BY s.supplier_id
        """,
        [
            sim_date,
            sim_date,
            sim_date,
            sim_date,
            sim_date,
            sim_date,
            sim_date,
        ],
    )


__all__ = [
    "OPEN_WHOLESALE_STATUSES",
    "demand_evidence_daily_floor",
    "inbound_pipeline_units_by_sku",
    "open_wholesale_units_by_sku",
    "warehouse_backlog",
    "warehouse_backlog_by_sku",
    "write_supplier_risk_daily",
]
