"""Supply Chain's inventory, inbound, supplier, and S&OP briefing."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Sequence

import duckdb

from agentic_company.agents import operating_policy, otb
from agentic_company.agents import procurement_visibility
from agentic_company.agents.comms import market_signals, visible_handoffs
from agentic_company.agents.dashboard_support import (
    PLAN_HORIZON_MONTHS,
    TOP_N_SKUS,
    brand,
    company_direction,
    demand_basis_by_sku,
    forecast_vs_actual,
    forward_months,
    one,
    render,
    rows,
    scalar,
    truncate,
)
from agentic_company.agents.forecast_uncertainty import forecast_scenarios
from agentic_company import department_kpis
from agentic_company.config import Settings
from agentic_company.engine.params import DEFAULT_SUPPLIER_DEPOSIT_PCT
from agentic_company.engine import projection, replenishment
from agentic_company.engine.operational_visibility import warehouse_backlog_by_sku
from agentic_company.erp import procure_to_pay_timing
from agentic_company.agents.dashboard_supply_chain_template import (
    TEMPLATE as _TEMPLATE,
)

# Alternates already qualified are context; the single-sourced rows are the risk.
_COVERED_SOURCING_ROWS = 4

# Days of inventory on hand this desk is expected to hold across the catalogue:
# enough cover to absorb a supplier slip inside a ten-week ocean lead time,
# without financing a quarter and a half of stock. This is Procurement's
# quarterly KPI, so the target and its band are taken from the registry that
# grades it — what the briefing tells the planner to hold has to be the number
# the bonus pays for.
TARGET_DIO_DAYS = department_kpis.METRICS["inventory_days_on_hand"].default_target
DIO_LOW_BAND = department_kpis.BAND_LOW
DIO_HIGH_BAND = department_kpis.BAND_HIGH

# Twenty-two buckets of numbers per SKU would not survive the prompt budget, so
# the grid renders as one mark per bucket — the shape is what a planner reads off
# it first — beside the one label worth quoting in a memo, the bucket that first
# closes short. Rows are severity-ordered, so a shorter table is a strictly
# better one: it spends its characters on the SKUs a buy can still change.
PROJECTION_ROWS = 7

# The open-PO list is no longer the arrival timeline — the grid is. What it is
# still for is the exact ids an expedite or a cancellation has to name, and those
# are the earliest arrivals; the tail rolls up so the units still reconcile.
OPEN_PO_ROWS = 8


def _projection_columns(item: projection.SkuProjection | None) -> dict[str, object]:
    if item is None:
        return {
            "position": None,
            "first_short": "—",
            "track": "",
            "daily_demand": None,
        }
    bucket = item.first_short_bucket
    return {
        "position": item.position,
        "first_short": "—" if bucket is None else bucket.label,
        "track": item.track(),
        # The bucket labels say when a line goes short; sizing the buy that fixes
        # it still needs a rate. Not the trailing rate — the grid draws
        # forecast-covered buckets from Sales' plan instead, and on a launch ramp
        # the two disagree by an order of magnitude. This is the demand the curve
        # actually used, averaged over the span the buy has to cover.
        "daily_demand": item.sizing_daily_demand,
    }


def _days_of_supply_summary(stock: Sequence[dict[str, object]]) -> str:
    """Days of supply in one line, now that the grid has replaced it as the plan."""
    values = sorted(
        float(row["days_of_supply"])
        for row in stock
        if row.get("days_of_supply") is not None
    )
    if not values:
        return "no published position yet"
    thin = sum(1 for value in values if value < 30)
    return f"median {values[len(values) // 2]:,.0f}, {thin} under 30"


def _demand_mix(grid: projection.ProjectionGrid) -> str:
    """Whose number the projection is drawing down, counted across SKUs.

    Sales' forecast and the trailing rate disagree by design — the forecast is
    where the company says it is going — so which one produced a shortage is part
    of the shortage.
    """
    counts: dict[str, int] = {}
    for item in grid.skus:
        counts[item.demand_source] = counts.get(item.demand_source, 0) + 1
    forecast = counts.get("forecast", 0) + counts.get("mixed", 0)
    trailing = counts.get("trailing", 0) + counts.get("mixed", 0)
    if not forecast:
        return "no forward channel forecast on file, all trailing rate"
    return f"{forecast} SKU(s) on Sales' forecast, {trailing} on trailing rate"


def render_supply_chain(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    nudges: Sequence[str] = (),
    settings: Settings | None = None,
) -> str:
    # Lazy to keep action_surface_models -> agents -> dashboards cycle-free.
    from agentic_company.action_surface_purchasing import (
        detect_release_guardrail_observations,
    )

    snapshot_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    )
    stock = rows(
        conn,
        "SELECT sku, on_hand_units, on_order_units, allocated_units, available_units, "
        "       days_of_supply, is_stocked_out, is_dead_stock "
        "FROM ops.inventory_snapshots WHERE sim_date = ? "
        "ORDER BY days_of_supply NULLS FIRST",
        [snapshot_date],
    )
    unit_costs = {
        row[0]: float(row[1] or 0)
        for row in conn.execute("SELECT sku, unit_cost FROM catalog.skus").fetchall()
    }
    ocean_per_unit = otb.freight_cost_per_unit(conn, sim_date, "ocean")
    # The forward grid, not days of supply, orders this table: a SKU with sixty
    # days of cover and nothing on the water is a worse problem than one with
    # twenty and a container landing in week two, and days of supply cannot say
    # so. `net_position_grid` already returns its SKUs worst-first.
    grid = projection.net_position_grid(conn, sim_date)
    projected = grid.by_sku()
    grid_rank = {item.sku: index for index, item in enumerate(grid.skus)}
    for row in stock:
        row["landed_unit_cost"] = unit_costs.get(row["sku"], 0.0) + ocean_per_unit
        row["flag"] = (
            "STOCKOUT"
            if row["is_stocked_out"]
            else ("dead stock" if row["is_dead_stock"] else "")
        )
        row.update(_projection_columns(projected.get(row["sku"])))
    stock.sort(key=lambda row: (grid_rank.get(row["sku"], len(grid_rank)), row["sku"]))
    flagged_stock = [
        row for row in stock if row["is_stocked_out"] or row["is_dead_stock"]
    ]
    routine_stock, stock_rollup = truncate(
        [
            row
            for row in stock
            if not row["is_stocked_out"] and not row["is_dead_stock"]
        ],
        min(TOP_N_SKUS, PROJECTION_ROWS),
        ("on_hand_units",),
        "sku",
    )
    # The summary stat covers every SKU, not the rows that survived truncation:
    # a median of the seven worst is not a median.
    dos_summary = _days_of_supply_summary(stock)

    inbound_rows = projection.inbound_state_rows(conn, sim_date)
    on_hand_by_sku = {
        str(row["sku"]): int(row["on_hand_units"] or 0) for row in stock
    }
    backlog_by_sku = warehouse_backlog_by_sku(conn, on_hand_by_sku)
    wholesale_totals = one(
        conn,
        """
        SELECT coalesce(sum(greatest(qty_ordered - coalesce(qty_shipped, 0), 0)), 0)
                   ::BIGINT AS open_units,
               count(*)::BIGINT AS orders,
               count(DISTINCT account_id)::BIGINT AS accounts
        FROM wholesale.wholesale_orders
        WHERE status IN ('pending', 'partially_shipped', 'open', 'partial')
          AND greatest(qty_ordered - coalesce(qty_shipped, 0), 0) > 0
        """,
    )
    availability_by_sku: dict[str, dict[str, object]] = {}
    for row in stock:
        sku = str(row["sku"])
        backlog = backlog_by_sku.get(sku, {})
        availability_by_sku[sku] = {
            "sku": sku,
            "available_units": int(row["available_units"] or 0),
            "allocated_units": int(row["allocated_units"] or 0),
            "arrived_undischarged_units": 0.0,
            "in_transit_units": 0.0,
            "in_production_units": 0.0,
            "stock_blocked_wholesale_units": int(
                backlog.get("stock_blocked_units", 0)
            ),
            "open_wholesale_units": int(backlog.get("demand_units", 0)),
        }
    for item in inbound_rows:
        sku = str(item["sku"])
        availability = availability_by_sku.setdefault(
            sku,
            {
                "sku": sku,
                "available_units": 0,
                "allocated_units": 0,
                "arrived_undischarged_units": 0.0,
                "in_transit_units": 0.0,
                "in_production_units": 0.0,
                "stock_blocked_wholesale_units": int(
                    backlog_by_sku.get(sku, {}).get(
                        "stock_blocked_units", 0
                    )
                ),
                "open_wholesale_units": int(
                    backlog_by_sku.get(sku, {}).get("demand_units", 0)
                ),
            },
        )
        state = str(item["physical_state"])
        if state in {"arrived-undischarged", "discharged-awaiting-receipt"}:
            key = "arrived_undischarged_units"
        elif state == "in-transit":
            key = "in_transit_units"
        else:
            key = "in_production_units"
        availability[key] = float(availability[key]) + float(
            item["remaining_units"] or 0.0
        )
    availability = sorted(
        (
            item
            for item in availability_by_sku.values()
            if item["open_wholesale_units"]
            or item["arrived_undischarged_units"]
            or item["in_transit_units"]
            or item["in_production_units"]
            or item["allocated_units"]
        ),
        key=lambda item: (
            -int(item["stock_blocked_wholesale_units"]),
            -int(item["open_wholesale_units"]),
            str(item["sku"]),
        ),
    )
    wholesale_backlog = {
        "open_units": int(wholesale_totals.get("open_units") or 0),
        "orders": int(wholesale_totals.get("orders") or 0),
        "accounts": int(wholesale_totals.get("accounts") or 0),
        "executable_units": sum(
            int(item["executable_units"])
            for item in backlog_by_sku.values()
        ),
        "stock_blocked_units": sum(
            int(item["stock_blocked_units"])
            for item in backlog_by_sku.values()
        ),
    }
    # A material exception must never be hidden inside the compact tail rollup.
    # Keep the ordinary top-N for context, then append every flagged row.
    stock = [*routine_stock, *flagged_stock]

    allocation_shortfalls = rows(
        conn,
        """
        SELECT json_extract_string(detail, '$.sku') AS sku,
               sum(coalesce(try_cast(json_extract_string(
                   detail, '$.shortfall_qty') AS BIGINT), 0))::BIGINT AS units,
               count(*)::BIGINT AS events
        FROM workflow.events
        WHERE workflow = 'order_to_cash'
          AND event_type = 'allocation_shortfall'
          AND sim_date >= ? AND sim_date < ?
        GROUP BY sku HAVING units >= 100
        ORDER BY units DESC, sku
        """,
        [sim_date - timedelta(days=7), sim_date],
    )

    po_by_id: dict[str, dict[str, object]] = {}
    state_priority = {
        "arrived-undischarged": 0,
        "discharged-awaiting-receipt": 1,
        "in-transit": 2,
        "in-production": 3,
    }
    for item in inbound_rows:
        po_id = str(item["po_id"])
        current = po_by_id.setdefault(
            po_id,
            {
                "po_id": po_id,
                "sku": str(item["sku"]),
                "ordered_units": float(item["ordered_units"] or 0.0),
                "remaining_units": 0.0,
                "received_units": 0.0,
                "freight_mode": item["freight_mode"],
                "physical_state": str(item["physical_state"]),
                "expected_available_date": item["expected_available_date"],
            },
        )
        current["remaining_units"] = float(current["remaining_units"]) + float(
            item["remaining_units"] or 0.0
        )
        current["received_units"] = float(current["received_units"]) + float(
            item["received_units"] or 0.0
        )
        if state_priority[str(item["physical_state"])] < state_priority[
            str(current["physical_state"])
        ]:
            current["physical_state"] = str(item["physical_state"])
        expected = item["expected_available_date"]
        if expected is not None and (
            current["expected_available_date"] is None
            or expected < current["expected_available_date"]
        ):
            current["expected_available_date"] = expected
    open_po_rows = sorted(
        po_by_id.values(),
        key=lambda item: (
            item["expected_available_date"] or date.max,
            str(item["po_id"]),
        ),
    )
    open_pos, open_pos_rollup = truncate(
        open_po_rows,
        OPEN_PO_ROWS,
        ("remaining_units", "ordered_units", "received_units"),
        "po_id",
    )
    pending_requests = rows(
        conn,
        "SELECT po_request_id, sim_date, sku, qty, supplier_id, freight_mode, "
        "       est_total_cost, request_type FROM ops.po_requests WHERE status = 'pending' "
        "ORDER BY sim_date, po_request_id LIMIT 12",
    )
    denied_requests = rows(
        conn,
        "SELECT po_request_id, sku, qty, coalesce(denied_reason, 'no reason given') AS denied_reason "
        "FROM ops.po_requests WHERE status = 'denied' AND sim_date >= ? "
        "ORDER BY sim_date DESC LIMIT 8",
        [sim_date - timedelta(days=35)],
    )
    recent_p2p_outcomes = rows(
        conn,
        "SELECT sim_date, event_type, document_type, document_id, outcome, "
        "       reason_code, to_status "
        "FROM workflow.events WHERE workflow = 'procure_to_pay' "
        "AND sim_date >= ? AND sim_date < ? "
        "AND document_type IN "
        "('purchase_request', 'purchase_order', 'container', 'receipt', "
        " 'inventory_disposition') "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 6",
        [sim_date - timedelta(days=35), sim_date],
    )
    recent_control_outcomes = rows(
        conn,
        """
        SELECT sim_date, event_type, document_type, document_id, outcome,
               reason_code, to_status,
               try_cast(json_extract_string(
                   detail, '$.approved_qty') AS BIGINT) AS requested_qty,
               try_cast(json_extract_string(
                   detail, '$.qty') AS BIGINT) AS applied_qty,
               try_cast(json_extract_string(
                   detail, '$.reserve_qty') AS BIGINT) AS reserve_qty
        FROM workflow.events
        WHERE workflow = 'procure_to_pay'
          AND sim_date >= ? AND sim_date < ?
          AND event_type IN (
              'request_purchase',
              'approve_purchase_request',
              'purchase_request_approved',
              'deny_purchase_request',
              'purchase_request_denied',
              'release_purchase_order',
              'purchase_order_created',
              'purchase_order_cancelled',
              'purchase_order_expedited',
              'inventory_policy_updated',
              'inventory_liquidation'
          )
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 25
        """,
        [sim_date - timedelta(days=8), sim_date],
    )
    recent_exception_dispositions = rows(
        conn,
        "SELECT sim_date, document_id, outcome, reason_code, to_status "
        "FROM workflow.events WHERE workflow = 'procure_to_pay' "
        "AND event_type = 'business_exception_disposition' "
        "AND sim_date >= ? AND sim_date < ? "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 12",
        [sim_date - timedelta(days=35), sim_date],
    )
    suppliers = rows(
        conn,
        "SELECT supplier_id, country, moq_units, lead_time_days, ocean_transit_days, "
        "       air_transit_days, reliability_score, "
        "       coalesce(payment_standing, 1.0) AS payment_standing, "
        "       coalesce(credit_hold, false) AS credit_hold, credit_hold_since, "
        "       credit_hold_release_date FROM catalog.suppliers "
        "WHERE coalesce(is_active, true) ORDER BY supplier_id",
    )
    supply_load = one(
        conn,
        """
        SELECT headcount, workload, capacity, utilization_pct, binding,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.active_skus') AS BIGINT), 0)
                   AS active_skus,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.open_purchase_orders') AS BIGINT), 0)
                   AS open_purchase_orders,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.containers_in_flight') AS BIGINT), 0)
                   AS containers_in_flight
        FROM hr.department_load_daily
        WHERE department_id = 'DEPT-SUPPLYCHAIN' AND sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    supplier_quotes = rows(
        conn,
        """
        SELECT quote_id, proposal_id, supplier_id,
               coalesce(json_extract_string(proposal_payload, '$.name'), '')
                   AS proposal_name,
               moq_units, lead_time_days, deposit_pct,
               status, reason_code, materialized_sku
        FROM ops.supplier_quote_commitments
        WHERE quote_date < ?
        ORDER BY quote_date DESC, quote_id
        LIMIT 8
        """,
        [sim_date],
    )

    plan_months = forward_months(sim_date, PLAN_HORIZON_MONTHS)
    plan_rows = projection.latest_forecast_by_sku(conn, sim_date, plan_months)
    by_sku: dict[str, dict[date, int]] = {}
    for row in plan_rows:
        by_sku.setdefault(row["sku"], {})[row["forecast_month"]] = int(
            row["forecast_units"] or 0
        )
    mtd = demand_basis_by_sku(conn, plan_months[0], sim_date)
    plan = sorted(
        (
            {
                "sku": sku,
                "months": [months.get(month, 0) for month in plan_months],
                "dtc_ordered_units": mtd.get(sku, {}).get("dtc_ordered_units", 0),
                "wholesale_ordered_units": mtd.get(sku, {}).get(
                    "wholesale_ordered_units", 0
                ),
                "wholesale_shipped_units": mtd.get(sku, {}).get(
                    "wholesale_shipped_units", 0
                ),
            }
            for sku, months in by_sku.items()
        ),
        key=lambda row: sum(row["months"]),
        reverse=True,
    )
    plan_sku_total = len(plan)
    plan = plan[:TOP_N_SKUS]

    warehouse = one(
        conn,
        "SELECT pallet_capacity, pallets_used, utilization_pct FROM ops.warehouse_shifts "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    containers_waiting = scalar(
        conn,
        "SELECT count(*) FROM ops.inbound_containers WHERE status = 'arrived'",
    )
    deposit_pct = scalar(
        conn,
        "SELECT value FROM ground_truth.params_daily WHERE param_path = 'supply.deposit_pct' "
        "AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    pallet_capacity = float(warehouse.get("pallet_capacity") or 0)
    pallets_used = float(warehouse.get("pallets_used") or 0)
    # NULL is a close that could not compute cover at all; 0.0 is a close that
    # measured an empty shelf. The board grades the second one, so the briefing
    # cannot report both as "nothing to measure".
    measured_dio = scalar(
        conn,
        "SELECT dio FROM finance.kpi_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    dio = float(measured_dio or 0.0)
    if measured_dio is None:
        dio_read = "no close yet to measure against."
    elif dio <= 0:
        dio_read = (
            "nothing on the shelf at the last close, which the banded target "
            "counts as a miss exactly as overstock does."
        )
    elif dio < TARGET_DIO_DAYS * DIO_LOW_BAND:
        dio_read = (
            "thin cover, so a supplier slip or a demand upswing becomes a "
            "stockout before a replacement buy can land."
        )
    elif dio > TARGET_DIO_DAYS * DIO_HIGH_BAND:
        dio_read = (
            "heavy, so cash and pallets are tied up in stock the network is "
            "not selling fast enough to justify."
        )
    else:
        dio_read = "in band."
    deposit_pct_value = float(
        deposit_pct if deposit_pct is not None else DEFAULT_SUPPLIER_DEPOSIT_PCT
    )
    supplier_terms_days = (
        procurement_visibility.resolved_supplier_payment_terms_days(
            conn, sim_date
        )
    )
    procurement = procurement_visibility.exposure_summary(
        conn,
        sim_date,
        deposit_pct=deposit_pct_value,
    )
    procurement_queue = procurement_visibility.queue_rows(
        conn,
        sim_date,
        limit=10,
    )
    procurement_maturities = procurement_visibility.maturity_rows(
        conn,
        sim_date,
        deposit_pct=deposit_pct_value,
        default_terms_days=supplier_terms_days,
    )
    supplier_risk_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.supplier_risk_daily WHERE sim_date < ?",
        [sim_date],
    )
    supplier_risk = rows(
        conn,
        """
        SELECT supplier_id, volume_share, open_po_count,
               open_po_value::DOUBLE AS open_po_value,
               slip_events_60d, avg_slip_days, payment_standing, credit_hold,
               qualified_skus, single_sourced_skus
        FROM ops.supplier_risk_daily
        WHERE sim_date = ?
        ORDER BY volume_share DESC, open_po_value DESC, supplier_id
        """,
        [supplier_risk_date],
    )
    sourcing_coverage = rows(
        conn,
        """
        SELECT s.sku, s.primary_supplier_id,
               count(DISTINCT t.supplier_id) FILTER (
                   WHERE t.supplier_id <> s.primary_supplier_id
               )::BIGINT AS qualified_alternates,
               CASE WHEN count(DISTINCT t.supplier_id) FILTER (
                            WHERE t.supplier_id <> s.primary_supplier_id
                        ) = 0
                    THEN 'SINGLE SOURCED' ELSE 'alternate qualified' END AS risk
        FROM catalog.skus s
        LEFT JOIN catalog.sku_supplier_terms t
          ON t.sku = s.sku AND t.status = 'active'
         AND t.effective_date <= ?
        WHERE coalesce(s.is_active, true)
        GROUP BY s.sku, s.primary_supplier_id
        ORDER BY qualified_alternates, s.sku
        """,
        [sim_date],
    )
    # A single-sourced SKU is a material exception the owner must be able to
    # act on, so the covered lines are what gets truncated here, never the risk.
    single_sourced = [
        row for row in sourcing_coverage if row["risk"] == "SINGLE SOURCED"
    ]
    covered = [row for row in sourcing_coverage if row["risk"] != "SINGLE SOURCED"]
    sourcing_coverage = [*single_sourced, *covered[:_COVERED_SOURCING_ROWS]]
    sourcing_options = rows(
        conn,
        """
        SELECT t.sku, t.supplier_id, t.unit_cost::DOUBLE AS unit_cost,
               t.moq_units, t.lead_time_days, t.effective_date
        FROM catalog.sku_supplier_terms t
        JOIN catalog.skus s USING (sku)
        JOIN catalog.suppliers sup USING (supplier_id)
        WHERE t.status = 'active' AND t.effective_date <= ?
          AND t.supplier_id <> s.primary_supplier_id
          AND coalesce(s.is_active, true)
          AND coalesce(sup.is_active, true)
          AND NOT coalesce(sup.credit_hold, false)
        ORDER BY t.sku, t.unit_cost, t.lead_time_days, t.supplier_id
        LIMIT 20
        """,
        [sim_date],
    )

    # Supplier quality reaches the customer as defective returns: inbound QC
    # rejects only about half of a factory's defects, so a bad supplier shows up
    # here weeks after it shows up on the dock. Second-sourcing is the lever.
    defect_returns = rows(
        conn,
        """
        SELECT r.sku, k.primary_supplier_id AS supplier_id,
               sum(CASE WHEN r.reason = 'defective' THEN r.qty ELSE 0 END)::BIGINT
                   AS defect_units,
               sum(CASE WHEN r.reason = 'defective' THEN r.qty ELSE 0 END)::DOUBLE
                   / nullif(sum(r.qty), 0) AS defect_share
        FROM dtc.returns r
        LEFT JOIN catalog.skus k USING (sku)
        WHERE r.sim_date >= ? AND r.sim_date < ?
        GROUP BY r.sku, k.primary_supplier_id
        HAVING sum(CASE WHEN r.reason = 'defective' THEN r.qty ELSE 0 END) > 0
        ORDER BY defect_share DESC, defect_units DESC, r.sku
        LIMIT 3
        """,
        [sim_date - timedelta(days=90), sim_date],
    )
    pending_qualifications = rows(
        conn,
        """
        SELECT qualification_id, sku, supplier_id, completion_date,
               (sampling_fee + tooling_transfer_cost)::DOUBLE AS total_cost
        FROM ops.supplier_qualifications
        WHERE status = 'pending'
        ORDER BY completion_date, qualification_id
        LIMIT 8
        """,
    )
    qualification_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, event_type, outcome, reason_code,
               to_status
        FROM workflow.events
        WHERE event_type IN (
            'supplier_qualification',
            'supplier_qualification_completed'
        )
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 6
        """,
        [sim_date - timedelta(days=90), sim_date],
    )

    # The planner buys against the same prorated lead time the reorder-point
    # formula reserves against, so it has to see the figure and the gap it closes.
    # Thin history is left off the briefing rather than reported: `realization`
    # would not plan against it either, and a ratio off two containers reads as a
    # finding when it is noise.
    lead_time_reality = procure_to_pay_timing.realized_lead_time_ratios(
        conn, sim_date
    ).realization(None)

    settings = settings or Settings()
    budget = otb.position(conn, settings, sim_date)
    recovery = otb.recovery_position(
        conn, sim_date, standard_budget=budget.budget
    )
    recovery_funding = otb.recovery_funding_rows(conn, sim_date, settings)
    purchasing_guardrails = detect_release_guardrail_observations(
        conn,
        sim_date,
        owner_role="supply_chain",
    )
    replenishment_review_candidates = replenishment.replenishment_candidates(
        conn,
        sim_date,
    )
    dead_stock_liquidations = [
        {
            "sku": item.sku,
            "on_hand_units": item.on_hand_units,
            "baseline_reserve_units": item.baseline_reserve_units,
            "liquidatable_units": item.liquidatable_units,
            "minimum_reorder_point_units": item.minimum_reorder_point_units,
            "minimum_safety_stock_units": item.minimum_safety_stock_units,
            "max_liquidatable_units": item.max_liquidatable_units,
            "max_pallets_freed": item.max_pallets_freed,
            "inbound_pipeline_units": item.inbound_pipeline_units,
        }
        for item in operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )
        if item.max_liquidatable_units > 0 or item.inbound_pipeline_units > 0
    ]

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        otb=budget,
        otb_source={
            "finance": "set by Finance",
            "ceo": "the CEO's envelope, Finance has not set one",
        }.get(budget.source, "derived"),
        recovery=recovery,
        recovery_source=(
            "set by Finance" if recovery.source == "finance" else "not set by Finance"
        ),
        recovery_funding=recovery_funding,
        otb_advisory=otb.is_advisory(settings),
        authority_limit=settings.purchasing.po_authority_limit,
        air_limit=settings.purchasing.air_expedite_limit,
        ocean_rate=otb.freight_cost_per_unit(conn, sim_date, "ocean"),
        air_rate=otb.freight_cost_per_unit(conn, sim_date, "air"),
        brand=brand(conn),
        sim_date=sim_date,
        procurement=procurement,
        procurement_queue=procurement_queue,
        procurement_maturities=procurement_maturities,
        snapshot_date=snapshot_date,
        stock=stock,
        stock_rollup=stock_rollup,
        availability=availability,
        wholesale_backlog=wholesale_backlog,
        dos_summary=dos_summary,
        demand_mix=_demand_mix(grid),
        replenishment_candidates=replenishment_review_candidates,
        dead_stock_liquidations=dead_stock_liquidations,
        allocation_shortfalls=allocation_shortfalls,
        open_pos=open_pos,
        open_pos_rollup=open_pos_rollup,
        pending_requests=pending_requests,
        denied_requests=denied_requests,
        purchasing_guardrails=purchasing_guardrails,
        recent_control_outcomes=recent_control_outcomes,
        recent_p2p_outcomes=recent_p2p_outcomes,
        recent_exception_dispositions=recent_exception_dispositions,
        suppliers=suppliers,
        lead_time_reality=lead_time_reality,
        lead_time_window_days=procure_to_pay_timing.REALIZED_WINDOW_DAYS,
        supplier_risk_date=supplier_risk_date,
        supplier_risk=supplier_risk,
        sourcing_coverage=sourcing_coverage,
        sourcing_options=sourcing_options,
        defect_returns=defect_returns,
        market_signals=market_signals(conn, "supply_chain", sim_date),
        handoffs=visible_handoffs(conn, "supply_chain", sim_date),
        pending_qualifications=pending_qualifications,
        qualification_outcomes=qualification_outcomes,
        supply_load=supply_load,
        supplier_quotes=supplier_quotes,
        plan_months=plan_months,
        plan=plan,
        plan_sku_cap=TOP_N_SKUS,
        plan_skus_withheld=max(0, plan_sku_total - TOP_N_SKUS),
        last_month=forecast_vs_actual(conn, sim_date, limit=6),
        forecast_scenarios=forecast_scenarios(
            conn,
            sim_date,
            months=plan_months,
            limit=TOP_N_SKUS * len(plan_months),
        ),
        dio=dio,
        dio_target=TARGET_DIO_DAYS,
        dio_read=dio_read,
        pallet_capacity=pallet_capacity,
        pallets_used=pallets_used,
        pallet_utilization=(pallets_used / pallet_capacity) if pallet_capacity else 0.0,
        containers_waiting=int(containers_waiting or 0),
        deposit_pct=deposit_pct_value,
        nudges=list(nudges),
    )
