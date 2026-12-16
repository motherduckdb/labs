"""Material business-exception detection at each applicable agent cadence."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

import duckdb

from agentic_company.action_surface_models import Observation, _one, _rows, _safe_json
from agentic_company.action_surface_crisis import detect_crisis_observations
from agentic_company.action_surface_purchasing import (
    detect_otb_stockout_observations,
    detect_release_guardrail_observations,
)


DETECTED_EXCEPTION_CATEGORIES = frozenset(
    {
        "ap_stress",
        "aggregate_exposure_breach",
        "backoffice_overload",
        "covenant_exposure",
        "dead_inventory",
        "discontinued_inbound",
        "idle_shift_capacity",
        "labor_capacity",
        "launch_governance",
        "launch_underperformance",
        "liquidity_stress",
        "late_arrival_expedite",
        "material_chargebacks",
        "pallet_capacity",
        "payroll_burn_vs_runway",
        "purchase_block",
        "receiving_congestion",
        "stockout",
        "otb_below_moq_with_stockouts",
        "supplier_credit_hold",
        "single_sourced_sku",
        "commitment_vs_supply_gap",
        "unhedged_supplier_concentration",
        "unfilled_demand",
        "wholesale_deterioration",
    }
)


def _latest_snapshot(conn: duckdb.DuckDBPyConnection, sim_date: date) -> date | None:
    row = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()
    return row[0] if row else None


def _exception(
    sim_date: date,
    category: str,
    owner_role: str,
    cadence: str,
    subject: str,
    materiality: float,
    summary: str,
    evidence: dict[str, Any],
) -> Observation:
    normalized = re.sub(r"[^A-Za-z0-9_.:-]+", "-", subject.strip()).strip("-")
    return Observation(
        exception_id=f"{category}:{normalized}",
        sim_date=sim_date,
        category=category,
        owner_role=owner_role,
        cadence=cadence,
        subject=subject,
        materiality=round(float(materiality), 2),
        summary=summary,
        evidence=evidence,
    )


def detect_observations(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[Observation]:
    """Material state visible immediately before ``sim_date`` decisions."""
    found: list[Observation] = []
    snapshot_date = _latest_snapshot(conn, sim_date)
    if snapshot_date is None:
        return found
    found.extend(detect_crisis_observations(conn, sim_date, snapshot_date))

    backoffice_loads = _rows(
        conn,
        """
        WITH latest AS (
            SELECT sim_date AS load_date, department_id, headcount,
                   workload::DOUBLE AS workload,
                   capacity::DOUBLE AS capacity,
                   utilization_pct::DOUBLE AS utilization_pct, binding,
                   workload_detail
            FROM hr.department_load_daily
            WHERE sim_date < ?
            QUALIFY row_number() OVER (
                PARTITION BY department_id ORDER BY sim_date DESC
            ) = 1
        )
        SELECT * FROM latest
        WHERE binding
        ORDER BY department_id
        """,
        [sim_date],
    )
    for row in backoffice_loads:
        department_id = str(row["department_id"])
        workload = float(row["workload"] or 0)
        capacity = float(row["capacity"] or 0)
        utilization = float(row["utilization_pct"] or 0)
        found.append(
            _exception(
                sim_date,
                "backoffice_overload",
                "ceo",
                "monthly",
                department_id,
                max(0.0, workload - capacity),
                (
                    f"{department_id} is binding at {workload:,.1f} workload "
                    f"against {capacity:,.1f} capacity "
                    f"({utilization:.0%} utilized)"
                ),
                {
                    "load_date": row["load_date"],
                    "department_id": department_id,
                    "headcount": int(row["headcount"] or 0),
                    "workload": workload,
                    "capacity": capacity,
                    "utilization_pct": utilization,
                    "binding": bool(row["binding"]),
                    "workload_detail": _safe_json(row["workload_detail"]),
                },
            )
        )

    inventory = _rows(
        conn,
        """
        WITH demand AS (
            SELECT sku, sum(units)::BIGINT AS units FROM (
                SELECT sku, sum(qty) AS units FROM dtc.order_items
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
                UNION ALL
                SELECT sku, sum(qty) AS units FROM wholesale.wholesale_order_items
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            ) GROUP BY sku
        ), inbound AS (
            SELECT sku, count(*)::BIGINT AS inbound_purchase_orders,
                   sum(qty)::BIGINT AS inbound_units,
                   sum(total_cost)::DOUBLE AS inbound_cost
            FROM ops.purchase_orders
            WHERE status IN ('in_production', 'in_transit')
            GROUP BY sku
        )
        SELECT i.sku, i.available_units, i.on_hand_units, i.on_order_units,
               i.days_of_supply, i.inventory_value::DOUBLE AS inventory_value,
               i.pallets_occupied::DOUBLE AS pallets_occupied,
               i.is_stocked_out, i.is_dead_stock,
               coalesce(d.units, 0)::BIGINT AS demand_28d,
               coalesce(b.inbound_purchase_orders, 0)::BIGINT
                   AS inbound_purchase_orders,
               coalesce(b.inbound_units, 0)::BIGINT AS inbound_units,
               coalesce(b.inbound_cost, 0)::DOUBLE AS inbound_cost
        FROM ops.inventory_snapshots i LEFT JOIN demand d USING (sku)
        LEFT JOIN inbound b USING (sku)
        WHERE i.sim_date = ?
        """,
        [
            sim_date - timedelta(days=28),
            sim_date,
            sim_date - timedelta(days=28),
            sim_date,
            snapshot_date,
        ],
    )
    total_inventory = sum(float(row["inventory_value"] or 0) for row in inventory)
    dead_threshold = max(25_000.0, total_inventory * 0.01)
    for item in inventory:
        sku = str(item["sku"])
        demand = int(item["demand_28d"] or 0)
        if item["is_stocked_out"] and demand >= 100:
            found.append(
                _exception(
                    sim_date,
                    "stockout",
                    "supply_chain",
                    "weekly",
                    sku,
                    demand,
                    f"{sku} is stocked out with {demand:,} units of 28-day demand",
                    {"snapshot_date": snapshot_date, **item},
                )
            )
        value = float(item["inventory_value"] or 0)
        inbound_cost = float(item["inbound_cost"] or 0)
        if item["is_dead_stock"] and max(value, inbound_cost) >= dead_threshold:
            inbound_summary = (
                f" with {int(item['inbound_units'] or 0):,} inbound units "
                f"still committed; cancel the inbound PO before disposing"
                if int(item["inbound_purchase_orders"] or 0)
                else ""
            )
            found.append(
                _exception(
                    sim_date,
                    "dead_inventory",
                    "supply_chain",
                    "weekly",
                    sku,
                    max(value, inbound_cost),
                    f"{sku} carries {value:,.0f} of dead inventory"
                    f"{inbound_summary}",
                    {"snapshot_date": snapshot_date, **item},
                )
            )

    found.extend(
        detect_otb_stockout_observations(
            conn,
            sim_date,
            snapshot_date=snapshot_date,
        )
    )

    shortfalls = _rows(
        conn,
        """
        SELECT json_extract_string(detail, '$.sku') AS sku,
               sum(coalesce(try_cast(json_extract_string(
                   detail, '$.shortfall_qty') AS BIGINT), 0))::BIGINT AS units,
               count(*)::BIGINT AS events
        FROM workflow.events
        WHERE workflow = 'order_to_cash' AND event_type = 'allocation_shortfall'
          AND sim_date >= ? AND sim_date < ?
        GROUP BY sku HAVING units >= 100
        """,
        [sim_date - timedelta(days=7), sim_date],
    )
    for row in shortfalls:
        subject = str(row["sku"] or "unknown-sku")
        found.append(
            _exception(
                sim_date,
                "unfilled_demand",
                "supply_chain",
                "weekly",
                subject,
                float(row["units"]),
                f"{subject} accumulated {row['units']:,} units of allocation shortfall",
                row,
            )
        )

    docks = _one(
        conn,
        """
        SELECT count(*)::BIGINT AS containers,
               coalesce(sum(demurrage_cost), 0)::DOUBLE AS demurrage,
               coalesce(sum(shipped_qty), 0)::BIGINT AS units
        FROM ops.inbound_containers WHERE status = 'arrived'
        """,
    )
    if int(docks.get("containers") or 0) >= 2 or float(docks.get("demurrage") or 0) >= 1_000:
        found.append(
            _exception(
                sim_date,
                "receiving_congestion",
                "warehouse",
                "weekly",
                "main-dock",
                float(docks.get("demurrage") or docks.get("units") or 0),
                f"{docks['containers']} arrived container(s) remain undischarged",
                docks,
            )
        )

    warehouse = _one(
        conn,
        """
        SELECT sim_date, shifts, units_ship_capacity, units_shipped_actual,
               units_receive_capacity, units_received_actual, pallet_capacity,
               pallets_used, utilization_pct
        FROM ops.warehouse_shifts WHERE sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    pallet_capacity = float(warehouse.get("pallet_capacity") or 0)
    pallets_used = float(warehouse.get("pallets_used") or 0)
    pallet_util = pallets_used / pallet_capacity if pallet_capacity else 0.0
    waiting = int(docks.get("containers") or 0)
    if pallet_util >= 0.90 and waiting:
        found.append(
            _exception(
                sim_date,
                "pallet_capacity",
                "warehouse",
                "weekly",
                "main-warehouse",
                pallet_util,
                f"pallet utilization is {pallet_util:.1%} with {waiting} container(s) waiting",
                warehouse,
            )
        )
    receive_cap = float(warehouse.get("units_receive_capacity") or 0)
    ship_cap = float(warehouse.get("units_ship_capacity") or 0)
    receive_util = float(warehouse.get("units_received_actual") or 0) / receive_cap if receive_cap else 0
    ship_util = float(warehouse.get("units_shipped_actual") or 0) / ship_cap if ship_cap else 0
    backlog = _one(
        conn,
        """
        SELECT coalesce(sum(qty_ordered - coalesce(qty_shipped, 0)), 0)::BIGINT AS units
        FROM wholesale.wholesale_orders
        WHERE status IN ('pending', 'partially_shipped', 'open', 'partial')
        """,
    )
    if (receive_util >= 0.95 and waiting) or (
        ship_util >= 0.95 and int(backlog.get("units") or 0) >= 100
    ):
        found.append(
            _exception(
                sim_date,
                "labor_capacity",
                "warehouse",
                "weekly",
                "main-warehouse",
                max(receive_util, ship_util),
                f"warehouse throughput is saturated with {int(backlog.get('units') or 0):,} units backlogged",
                {
                    **warehouse,
                    "receive_utilization": receive_util,
                    "ship_utilization": ship_util,
                    "backlog_units": int(backlog.get("units") or 0),
                },
            )
        )

    idle_shift_days = _rows(
        conn,
        """
        SELECT sim_date, shifts, units_ship_capacity, units_shipped_actual,
               utilization_pct, backlog_executable_units,
               backlog_stock_blocked_units
        FROM ops.warehouse_shifts
        WHERE sim_date < ?
        ORDER BY sim_date DESC
        LIMIT 3
        """,
        [sim_date],
    )
    if (
        len(idle_shift_days) == 3
        and all(int(row["shifts"] or 0) == 3 for row in idle_shift_days)
        and all(
            float(row["utilization_pct"] or 0) < 0.30
            for row in idle_shift_days
        )
        and all(
            int(row["backlog_stock_blocked_units"] or 0)
            > int(row["backlog_executable_units"] or 0)
            for row in idle_shift_days
        )
    ):
        latest_idle = idle_shift_days[0]
        blocked_units = int(
            latest_idle["backlog_stock_blocked_units"] or 0
        )
        executable_units = int(latest_idle["backlog_executable_units"] or 0)
        found.append(
            _exception(
                sim_date,
                "idle_shift_capacity",
                "warehouse",
                "weekly",
                "main-warehouse",
                blocked_units - executable_units,
                (
                    "three straight 3-shift days ran below 30% outbound "
                    f"utilization while {blocked_units:,} stock-blocked units "
                    f"exceeded {executable_units:,} executable units"
                ),
                {"days": idle_shift_days},
            )
        )

    bad_inbound = _rows(
        conn,
        """
        SELECT p.sku, count(*)::BIGINT AS purchase_orders,
               sum(p.qty)::BIGINT AS units, sum(p.total_cost)::DOUBLE AS cost
        FROM ops.purchase_orders p JOIN catalog.skus s USING (sku)
        WHERE p.status IN ('in_production', 'in_transit')
          AND s.discontinued_date IS NOT NULL
          AND s.discontinued_date < ?
        GROUP BY p.sku
        """,
        [sim_date],
    )
    for row in bad_inbound:
        found.append(
            _exception(
                sim_date,
                "discontinued_inbound",
                "supply_chain",
                "weekly",
                str(row["sku"]),
                float(row["cost"] or 0),
                f"{row['sku']} is discontinued with {row['units']:,} units still inbound",
                row,
            )
        )

    purchase_blocks = _rows(
        conn,
        """
        SELECT po_request_id, sku, qty, request_type, status, denied_reason,
               est_total_cost::DOUBLE AS est_total_cost, sim_date AS requested_date
        FROM ops.po_requests
        WHERE status IN ('pending', 'denied') AND sim_date >= ? AND sim_date < ?
          AND (status = 'denied' OR sim_date <= ?)
        ORDER BY sim_date, po_request_id
        """,
        [sim_date - timedelta(days=35), sim_date, sim_date - timedelta(days=7)],
    )
    for row in purchase_blocks:
        owner_role = (
            "supply_chain" if str(row["status"]) == "denied" else "finance"
        )
        found.append(
            _exception(
                sim_date,
                "purchase_block",
                owner_role,
                "weekly",
                str(row["po_request_id"]),
                float(row["est_total_cost"] or 0),
                f"{row['po_request_id']} is {row['status']} ({row['request_type']})",
                row,
            )
        )

    found.extend(detect_release_guardrail_observations(conn, sim_date))

    cash_blocked_releases = _rows(
        conn,
        """
        SELECT e.document_id AS po_request_id, r.sku, r.qty, r.request_type,
               r.status, e.reason_code AS denied_reason,
               r.est_total_cost::DOUBLE AS est_total_cost,
               e.sim_date AS rejected_date, e.event_id
        FROM workflow.events e
        LEFT JOIN ops.po_requests r ON r.po_request_id = e.document_id
        WHERE e.workflow = 'procure_to_pay'
          AND e.event_type = 'release_purchase_order'
          AND e.outcome = 'rejected'
          AND e.reason_code IN (
              'insufficient_liquidity',
              'open_to_buy_exceeded',
              'outside_policy'
          )
          AND e.sim_date >= ? AND e.sim_date < ?
          AND coalesce(r.po_id, '') = ''
        QUALIFY row_number() OVER (
            PARTITION BY e.document_id ORDER BY e.sim_date DESC, e.event_id DESC
        ) = 1
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    already_detected_blocks = {
        str(row["po_request_id"]) for row in purchase_blocks
    }
    for row in cash_blocked_releases:
        request_id = str(row["po_request_id"])
        if request_id in already_detected_blocks:
            continue
        found.append(
            _exception(
                sim_date,
                "purchase_block",
                "finance",
                "weekly",
                request_id,
                float(row["est_total_cost"] or 0),
                f"{request_id} could not release: {row['denied_reason']}",
                row,
            )
        )

    latest_cash = _one(
        conn,
        """
        SELECT sim_date, closing_cash::DOUBLE AS closing_cash,
               credit_line_limit::DOUBLE AS credit_line_limit,
               credit_line_drawn::DOUBLE AS credit_line_drawn,
               available_liquidity::DOUBLE AS available_liquidity
        FROM finance.cash_daily WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    minimum_cash = conn.execute(
        """
        SELECT value FROM ground_truth.params_daily
        WHERE param_path = 'finance.min_cash_buffer' AND sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    minimum_cash_value = float(minimum_cash[0] if minimum_cash else 0)
    closing_cash = float(latest_cash.get("closing_cash") or 0)
    available_liquidity = float(latest_cash.get("available_liquidity") or 0)
    limit = float(latest_cash.get("credit_line_limit") or 0)
    drawn = float(latest_cash.get("credit_line_drawn") or 0)
    liquidity_stress = (
        closing_cash < minimum_cash_value
        or available_liquidity < max(minimum_cash_value * 1.25, 100_000)
        or (limit > 0 and drawn / limit >= 0.85)
    )
    if liquidity_stress:
        found.append(
            _exception(
                sim_date,
                "liquidity_stress",
                "finance",
                "weekly",
                "company-liquidity",
                max(0.0, minimum_cash_value - closing_cash, drawn),
                f"cash/liquidity is stressed: {closing_cash:,.0f} cash, {drawn:,.0f}/{limit:,.0f} revolver",
                {**latest_cash, "minimum_cash_buffer": minimum_cash_value},
            )
        )

    overdue_ap = _one(
        conn,
        """
        SELECT count(*)::BIGINT AS bills,
               coalesce(sum(amount - coalesce(amount_paid, 0)), 0)::DOUBLE AS amount
        FROM finance.ap_bills
        WHERE coalesce(status, 'open') <> 'paid' AND due_date < ?
        """,
        [sim_date],
    )
    overdue_amount = float(overdue_ap.get("amount") or 0)
    if overdue_amount >= max(25_000.0, max(closing_cash, 0.0) * 0.10):
        found.append(
            _exception(
                sim_date,
                "ap_stress",
                "finance",
                "weekly",
                "overdue-ap",
                overdue_amount,
                f"{overdue_ap['bills']} overdue supplier bill(s) total {overdue_amount:,.0f}",
                overdue_ap,
            )
        )

    supplier_holds = _rows(
        conn,
        """
        SELECT s.supplier_id, s.payment_standing::DOUBLE AS payment_standing,
               s.credit_hold_since, s.credit_hold_release_date,
               s.credit_hold_reason,
               count(b.bill_id)::BIGINT AS overdue_bills,
               coalesce(sum(
                   b.amount - coalesce(b.amount_paid, 0)
               ), 0)::DOUBLE AS overdue_amount
        FROM catalog.suppliers s
        LEFT JOIN finance.ap_bills b
          ON b.supplier_id = s.supplier_id
         AND b.status IN ('open', 'partially_paid')
         AND b.due_date < ?
        WHERE coalesce(s.credit_hold, false)
        GROUP BY s.supplier_id, s.payment_standing, s.credit_hold_since,
                 s.credit_hold_release_date, s.credit_hold_reason
        ORDER BY s.supplier_id
        """,
        [sim_date],
    )
    for row in supplier_holds:
        supplier_id = str(row["supplier_id"])
        overdue = float(row["overdue_amount"] or 0)
        standing = float(row["payment_standing"] or 0)
        found.append(
            _exception(
                sim_date,
                "supplier_credit_hold",
                "finance",
                "weekly",
                supplier_id,
                max(overdue, (1.0 - standing) * 100.0),
                (
                    f"{supplier_id} is refusing new orders on credit hold "
                    f"with {int(row['overdue_bills'] or 0)} overdue bill(s)"
                ),
                {
                    "supplier_id": supplier_id,
                    "payment_standing": standing,
                    "credit_hold_since": row["credit_hold_since"],
                    "credit_hold_release_date": row[
                        "credit_hold_release_date"
                    ],
                    "credit_hold_reason": row["credit_hold_reason"],
                    "overdue_bills": int(row["overdue_bills"] or 0),
                    "overdue_amount": overdue,
                },
            )
        )

    ebitda = conn.execute(
        "SELECT coalesce(sum(ebitda), 0) FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    ).fetchone()[0]
    if liquidity_stress or overdue_amount >= 25_000 or float(ebitda or 0) < 0:
        facilities = _rows(
            conn,
            """
            SELECT facility_id, covenant_notes, outstanding_balance::DOUBLE AS outstanding
            FROM finance.debt_facilities
            WHERE coalesce(status, 'active') = 'active'
              AND coalesce(outstanding_balance, 0) > 0
              AND length(trim(coalesce(covenant_notes, ''))) > 0
            """,
        )
        for row in facilities:
            found.append(
                _exception(
                    sim_date,
                    "covenant_exposure",
                    "finance",
                    "weekly",
                    str(row["facility_id"]),
                    float(row["outstanding"] or 0),
                    f"{row['facility_id']} covenant exposure accompanies current cash/AP stress",
                    {**row, "ebitda_28d": float(ebitda or 0)},
                )
            )

    accounts = _rows(
        conn,
        """
        WITH shipments AS (
            SELECT s.account_id, avg(s.fill_rate) AS fill_rate,
                   sum(s.qty_shipped * coalesce(o.unit_price, 0))::DOUBLE AS revenue
            FROM wholesale.wholesale_shipments s
            LEFT JOIN wholesale.wholesale_orders o USING (wholesale_order_id)
            WHERE s.sim_date >= ? AND s.sim_date < ? GROUP BY s.account_id
        ), chargebacks AS (
            SELECT account_id, sum(amount)::DOUBLE AS amount
            FROM wholesale.chargebacks
            WHERE sim_date >= ? AND sim_date < ? GROUP BY account_id
        )
        SELECT a.account_id, a.name, a.fill_rate_requirement,
               s.fill_rate, coalesce(s.revenue, 0)::DOUBLE AS revenue,
               coalesce(c.amount, 0)::DOUBLE AS chargebacks
        FROM wholesale.retail_accounts a
        LEFT JOIN shipments s USING (account_id)
        LEFT JOIN chargebacks c USING (account_id)
        WHERE coalesce(a.status, 'active') = 'active'
        """,
        [
            sim_date - timedelta(days=28),
            sim_date,
            sim_date - timedelta(days=28),
            sim_date,
        ],
    )
    for row in accounts:
        required = float(row["fill_rate_requirement"] or 0)
        actual = float(row["fill_rate"] or 1)
        chargebacks = float(row["chargebacks"] or 0)
        revenue = float(row["revenue"] or 0)
        if actual + 0.005 < required:
            found.append(
                _exception(
                    sim_date,
                    "wholesale_deterioration",
                    "sales",
                    "monthly",
                    str(row["account_id"]),
                    (required - actual) * max(revenue, 1),
                    f"{row['name']} fills at {actual:.1%} against {required:.1%}",
                    row,
                )
            )
        if chargebacks >= max(10_000.0, revenue * 0.01):
            found.append(
                _exception(
                    sim_date,
                    "material_chargebacks",
                    "sales",
                    "monthly",
                    str(row["account_id"]),
                    chargebacks,
                    f"{row['name']} incurred {chargebacks:,.0f} of 28-day chargebacks",
                    row,
                )
            )

    pending_launches = _pending_launch_proposals(conn, sim_date)
    for proposal in pending_launches:
        found.append(
            _exception(
                sim_date,
                "launch_governance",
                "ceo",
                "monthly",
                proposal["name"],
                float(proposal.get("tooling_cost") or proposal.get("target_price") or 1),
                f"launch proposal {proposal['name']} awaits approval, rejection, or escalation",
                proposal,
            )
        )
    pending_quotes = _rows(
        conn,
        """
        SELECT quote_id, proposal_id, proposal_decision_id, negotiation_id,
               quote_date, supplier_id, proposed_sku,
               unit_cost::DOUBLE AS unit_cost,
               tooling_cost::DOUBLE AS tooling_cost,
               moq_units, lead_time_days, deposit_pct,
               target_price::DOUBLE AS target_price,
               proposal_payload, status, reason_code
        FROM ops.supplier_quote_commitments
        -- Quotes are sourced after the CEO phase in monthly S&OP. A quote
        -- created today cannot have been in today's CEO briefing; it first
        -- becomes an applicable governance exception next month.
        WHERE status = 'pending' AND quote_date < ?
        ORDER BY quote_date, quote_id
        """,
        [sim_date],
    )
    for quote in pending_quotes:
        proposal_payload = _safe_json(quote.get("proposal_payload"))
        quote["proposal_name"] = str(
            proposal_payload.get("name") or quote["proposed_sku"]
        )
        found.append(
            _exception(
                sim_date,
                "launch_governance",
                "ceo",
                "monthly",
                str(quote["quote_id"]),
                float(quote["tooling_cost"] or 1),
                (
                    f"supplier quote {quote['quote_id']} for "
                    f"{quote['proposal_name']} awaits exact capex authority"
                ),
                quote,
            )
        )
    underperforming_launches = _rows(
        conn,
        """
        WITH demand AS (
            SELECT sku, sum(units)::BIGINT AS units_90d FROM (
                SELECT sku, sum(qty) AS units
                FROM dtc.order_items
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
                UNION ALL
                SELECT sku, sum(qty_shipped) AS units
                FROM wholesale.wholesale_shipments
                WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            ) GROUP BY sku
        )
        SELECT k.sku, k.product_id, k.launch_date,
               coalesce(d.units_90d, 0)::BIGINT AS units_90d,
               i.on_hand_units, i.days_of_supply,
               i.inventory_value::DOUBLE AS inventory_value,
               i.is_dead_stock
        FROM catalog.skus k
        LEFT JOIN demand d USING (sku)
        LEFT JOIN ops.inventory_snapshots i
          ON i.sku = k.sku AND i.sim_date = ?
        WHERE coalesce(k.is_active, true)
          AND k.launch_date >= ? AND k.launch_date <= ?
          AND coalesce(i.inventory_value, 0) >= 25000
          AND (coalesce(i.is_dead_stock, false) OR coalesce(d.units_90d, 0) < 50)
        """,
        [
            sim_date - timedelta(days=90),
            sim_date,
            sim_date - timedelta(days=90),
            sim_date,
            snapshot_date,
            sim_date - timedelta(days=180),
            sim_date - timedelta(days=30),
        ],
    )
    for launch in underperforming_launches:
        found.append(
            _exception(
                sim_date,
                "launch_underperformance",
                "product",
                "monthly",
                str(launch["sku"]),
                float(launch["inventory_value"] or 0),
                f"{launch['sku']} launched {launch['launch_date']} but sold only "
                f"{int(launch['units_90d'] or 0):,} units with "
                f"{float(launch['inventory_value'] or 0):,.0f} at cost",
                launch,
            )
        )
    return found


def _pending_launch_proposals(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[dict[str, Any]]:
    product_row = conn.execute(
        """
        SELECT sim_date, payload FROM ground_truth.decisions
        WHERE decision_type = 'product_plan' AND sim_date < ?
        ORDER BY sim_date DESC, decision_id DESC LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    if not product_row:
        return []
    payload = _safe_json(product_row[1])
    proposals = list(
        (
            payload.get("platform_proposals")
            if "platform_proposals" in payload
            else payload.get("new_products")
        )
        or []
    ) + [
        {
            "name": p.get("variant_name") or p.get("colorway") or "",
            "product_id": p.get("product_id"),
            "target_price": p.get("target_price"),
            "kind": "product_variant",
        }
        for p in (
            payload.get("product_variant_proposals")
            or payload.get("colorway_proposals")
            or []
        )
    ]
    ceo_row = conn.execute(
        """
        SELECT payload FROM ground_truth.decisions
        WHERE decision_type = 'ceo_decision' AND sim_date > ? AND sim_date < ?
        ORDER BY sim_date DESC, decision_id DESC LIMIT 1
        """,
        [product_row[0], sim_date],
    ).fetchone()
    rulings: set[str] = set()
    if ceo_row:
        ceo = _safe_json(ceo_row[0])
        rulings = {
            str(value).strip().casefold()
            for field in ("launch_approvals", "launch_rejections")
            for value in (ceo.get(field) or [])
        }
    return [
        proposal
        for proposal in proposals
        if proposal.get("name")
        and str(proposal["name"]).strip().casefold() not in rulings
    ]
