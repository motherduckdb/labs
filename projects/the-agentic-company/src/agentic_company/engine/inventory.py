"""Inventory policy, physical stock shrinkage, and daily stock projections.

Procure-to-pay owns purchase requests, purchase orders, inbound containers,
receipts, supplier bills, and their lifecycle transitions.  This module keeps
only inventory policy/calculation and delegates every P2P mutation.
"""

from __future__ import annotations

import json
import math
from datetime import timedelta

from agentic_company.agents.schemas import SupplyPlan
from agentic_company.db.bulk import insert_rows
from agentic_company.engine.context import DayContext
from agentic_company.engine.demand_signal import trailing_daily_demand
from agentic_company.engine.operational_visibility import (
    demand_evidence_daily_floor,
)
from agentic_company.engine.replenishment import (
    inventory_position,
    replenishment_candidates,
)
from agentic_company.erp import procure_to_pay
from agentic_company.erp.procure_to_pay import FREIGHT_ACCOUNT, freight_cost_for
from agentic_company.erp import procure_to_pay_daily
from agentic_company.erp import purchasing_defaults

INVENTORY_ACCOUNT = "1200"


def run_day(ctx: DayContext) -> None:
    # Carry persisted reservations into the day before any physical process can
    # remove stock. Downstream O2C phases maintain this projection in memory.
    ctx.refresh_allocations()
    _run_supply_plan_controls(ctx)
    procure_to_pay.release_approved_requests(ctx)
    procure_to_pay_daily.ship_completed_production(ctx)
    procure_to_pay_daily.advance_containers(ctx)
    procure_to_pay_daily.receive_containers(ctx)
    _shrinkage(ctx)
    if ctx.params.supply.auto_replenish_enabled:
        auto_replenish(ctx)
        procure_to_pay.release_approved_requests(ctx)


def _run_supply_plan_controls(ctx: DayContext) -> None:
    """Apply today's persisted SupplyPlan controls before inbound receiving.

    Supply decisions are recorded before the physics context exists. Reading
    the decision here keeps liquidation and PO cancellation on the same
    inventory/P2P command paths as all other physical effects without adding a
    shared dispatcher or a second source of truth.
    """
    row = ctx.conn.execute(
        "SELECT decision_id, payload FROM ground_truth.decisions "
        "WHERE sim_date = ? AND decision_type = 'supply_plan' "
        "ORDER BY decision_id DESC LIMIT 1",
        [ctx.sim_date],
    ).fetchone()
    if row is None or not row[1]:
        return
    payload = json.loads(row[1])
    # `_record_decision` stores rationale and memo_summary in their dedicated
    # columns, so restore the decision-model fields before validation.
    payload.setdefault("rationale", "")
    payload.setdefault("memo_summary", "")
    plan = SupplyPlan.model_validate(payload)
    decision_id = str(row[0])
    for ordinal, po_id in enumerate(plan.cancel_purchase_order_ids, start=1):
        procure_to_pay_daily.cancel_purchase_order(
            ctx,
            procure_to_pay.CancelPurchaseOrder(
                event_id=f"EVT-P2P-CANCEL-{ctx.sim_date:%Y%m%d}-{ordinal:04d}",
                sim_date=ctx.sim_date,
                po_id=po_id,
                correlation_id=decision_id,
            ),
        )
    for ordinal, proposal in enumerate(plan.liquidation_proposals, start=1):
        procure_to_pay_daily.liquidate_inventory(
            ctx,
            procure_to_pay.LiquidateInventory(
                event_id=f"EVT-P2P-LIQ-{ctx.sim_date:%Y%m%d}-{ordinal:04d}",
                sim_date=ctx.sim_date,
                sku=proposal.sku,
                qty=proposal.qty,
                discount_pct=proposal.discount_pct,
                correlation_id=decision_id,
            ),
        )


def _shrinkage(ctx: DayContext) -> None:
    rate = ctx.params.inventory.shrinkage_rate_daily
    if rate <= 0:
        return
    rng = ctx.rng("shrinkage")
    total_value = 0.0
    for sku, qty in list(ctx.on_hand.items()):
        # Reservations are a physical claim, not merely a demand forecast.
        # Shrinking promised units without releasing their allocations creates
        # inventory that two parts of the company simultaneously believe they
        # own. Preserve the total-stock loss calculation and random stream, but
        # cap the actual loss at unreserved shelf stock.
        if qty < 500:
            continue
        planned_loss = int(qty * rate) + (
            1 if rng.random() < (qty * rate) % 1 else 0
        )
        lost = min(planned_loss, ctx.available(sku))
        if lost <= 0:
            continue
        total_value += ctx.consume(sku, lost) * ctx.cost_of(sku)
    if total_value > 0.005:
        ctx.ledger.post(
            "shrinkage",
            [("5100", total_value), (INVENTORY_ACCOUNT, -total_value)],
            memo="cycle-count shrinkage",
            ref_type="shrinkage",
            ref_id=f"SHRINK-{ctx.sim_date:%Y%m%d}",
            causation_type="inventory_policy",
            causation_id=f"SHRINK-{ctx.sim_date:%Y%m%d}",
            correlation_id=f"SHRINK-{ctx.sim_date:%Y%m%d}",
        )


def auto_replenish(ctx: DayContext) -> None:
    """Turn the reorder-point policy into requests and explicit approvals.

    Both the trigger and the buy size are measured against the inventory
    *position* — shelf stock plus what is already on the water, less what is
    already promised — so a SKU with a container inbound is not bought again and
    a SKU already above its target is not bought at all. The depth is
    :func:`engine.replenishment.buy_headroom_units`, the same forecast-aware
    target used by the weekly candidate surface and planned-buy clamp. Supplier
    minimums and the order multiple round the result up afterwards, never down.
    """
    on_order = _on_order_units(ctx)
    live_positions = {
        sku: inventory_position(
            ctx.on_hand.get(sku, 0),
            on_order.get(sku, 0),
            ctx.allocated.get(sku, 0),
        )
        for sku in ctx.skus
    }
    candidates = replenishment_candidates(
        ctx.conn,
        ctx.sim_date,
        params=ctx.params,
        position_by_sku=live_positions,
    )
    if not candidates:
        return
    suppliers = _suppliers(ctx)
    if not suppliers:
        return
    seq = 0
    for candidate in candidates:
        sku = candidate.sku
        info = ctx.skus.get(sku)
        supplier_id = candidate.supplier_id
        if info is None or supplier_id is None:
            continue
        supplier = suppliers.get(supplier_id)
        if supplier is None:
            continue
        rate = candidate.daily_demand
        qty = candidate.recommended_qty
        mode = (
            "air"
            if ctx.on_hand.get(sku, 0) / rate
            < ctx.params.supply.expedite_air_threshold_days
            else "ocean"
        )
        unit_cost = round(
            candidate.unit_cost
            * ctx.params.supplier(supplier_id).unit_cost_multiplier,
            2,
        )
        freight = freight_cost_for(ctx, mode, qty)
        seq += 1
        request_id = f"POR-{ctx.sim_date:%Y%m%d}-AUTO-{seq:04d}"
        requested = procure_to_pay.request_purchase(
            ctx.conn,
            procure_to_pay.RequestPurchase(
                command_id=f"AUTO-REQUEST-{request_id}",
                sim_date=ctx.sim_date,
                request_id=request_id,
                sku=sku,
                qty=qty,
                supplier_id=supplier_id,
                freight_mode=mode,
                needed_by=None,
                requested_by="replenishment_policy",
                actor_type="system",
                est_unit_cost=unit_cost,
                est_freight_cost=freight,
                est_total_cost=round(unit_cost * qty + freight, 2),
                request_type="auto_replenish",
                demand_backed_qty=candidate.demand_backed_qty,
                demand_backed_landed=round(
                    (unit_cost * qty + freight)
                    * candidate.demand_backed_qty
                    / qty,
                    2,
                ) if qty else 0.0,
                decision_id=f"POLICY-REPLENISH-{ctx.sim_date}",
                causation_type="policy",
                causation_id="reorder_point_policy",
            ),
        )
        if requested.accepted:
            procure_to_pay.approve_purchase_request(
                ctx.conn,
                procure_to_pay.ApprovePurchaseRequest(
                    command_id=f"AUTO-APPROVE-{request_id}",
                    sim_date=ctx.sim_date,
                    request_id=request_id,
                    actor_id="replenishment_policy",
                    causation_type="policy",
                    causation_id="reorder_point_policy",
                ),
            )


def _trailing_daily_demand(ctx: DayContext, days: int) -> dict[str, float]:
    demand = trailing_daily_demand(ctx.conn, ctx.sim_date, days=days)
    launch_horizon = ctx.sim_date + timedelta(
        days=max(1, int(math.ceil(ctx.params.supply.reorder_point_days)))
    )
    for sku, info in ctx.skus.items():
        if info.is_active and (
            info.launch_date is None or info.launch_date <= launch_horizon
        ) and (
            info.discontinued_date is None
            or info.discontinued_date > ctx.sim_date
        ):
            demand.setdefault(sku, 0.5 * max(0.2, info.demand_index))
    return demand


def _dead_stock_demand_rate(ctx: DayContext, days: int) -> dict[str, float]:
    """Demand rate for the days-of-supply read the dead-stock flag sits on.

    Trailing orders alone can go dark for a full window while a SKU is still
    plainly alive: one large open wholesale order suppresses that retailer's
    new bookings until it ships or cancels, and the resulting hole reads as a
    demand death. A flag whose consequence is selling the warehouse at salvage
    recovery must weigh the evidence that the stock still sells — the open
    order itself and the placed shelf — so the trailing rate is raised to the
    shared demand-evidence floor before days of supply are computed. Buying
    policy deliberately does not use this rate: folding open orders into the
    one trailing signal would double-count bookings still inside the window.
    """
    demand = _trailing_daily_demand(ctx, days=days)
    floor = demand_evidence_daily_floor(ctx.conn, ctx.sim_date, ctx.params)
    for sku, rate in floor.items():
        info = ctx.skus.get(sku)
        # A discontinued SKU's placement cannot book future orders — the
        # weekly cycle skips non-sellable SKUs — so its shelf is not evidence
        # and the stock stays flaggable for disposition.
        if info is None or not info.sellable_on(ctx.sim_date):
            continue
        if rate > demand.get(sku, 0.0):
            demand[sku] = rate
    return demand


def _on_order_units(ctx: DayContext) -> dict[str, int]:
    rows = ctx.conn.execute(
        """
        SELECT sku, sum(units) FROM (
            SELECT p.sku, p.qty AS units
            FROM ops.purchase_orders p
            WHERE p.status = 'in_production'
            UNION ALL
            SELECT p.sku,
                   coalesce(sum(c.shipped_qty), 0)
                   - coalesce((SELECT sum(r.qty_received + r.qty_damaged)
                               FROM ops.po_receipts r WHERE r.po_id = p.po_id), 0)
            FROM ops.purchase_orders p
            JOIN ops.inbound_containers c ON c.po_id = p.po_id
            WHERE p.status = 'in_transit'
            GROUP BY p.sku, p.po_id
        ) GROUP BY sku
        """
    ).fetchall()
    return {sku: int(units or 0) for sku, units in rows}


def _suppliers(ctx: DayContext) -> dict[str, dict]:
    rows = ctx.conn.execute(
        "SELECT supplier_id, coalesce(moq_units, ?) FROM catalog.suppliers "
        "WHERE coalesce(is_active, true) ORDER BY supplier_id",
        [purchasing_defaults.DEFAULT_MOQ_UNITS],
    ).fetchall()
    return {row[0]: {"moq_units": int(row[1])} for row in rows}
def write_snapshot(
    ctx: DayContext,
    *,
    allocations_are_current: bool = False,
) -> None:
    """Close the day's stock position and flag stockouts and dead stock."""
    demand = _dead_stock_demand_rate(ctx, days=28)
    on_order = _on_order_units(ctx)
    if not allocations_are_current:
        # Standalone callers still get a fresh reservation projection. The
        # simulation passes True because wholesale and DTC maintain
        # ctx.allocated as they reserve, ship, or release units, and no later
        # daily phase mutates reservations before this close snapshot.
        ctx.refresh_allocations()
    allocated = ctx.allocated
    wp = ctx.params.warehouse
    ip = ctx.params.inventory
    rows = []
    stockouts = dead_units = 0
    dead_value = total_value = 0.0
    for sku, info in sorted(ctx.skus.items()):
        on_hand = int(ctx.on_hand.get(sku, 0))
        alloc = int(allocated.get(sku, 0))
        available = max(0, on_hand - alloc)
        rate = demand.get(sku, 0.0)
        dos = on_hand / rate if rate > 0.001 else (999.0 if on_hand > 0 else 0.0)
        cost = ctx.cost_of(sku)
        value = round(on_hand * cost, 2)
        total_value += value
        per_pallet = info.units_per_pallet(wp.units_per_pallet)
        stocked_out = available <= 0 and info.sellable_on(ctx.sim_date)
        is_dead = (
            on_hand >= ip.dead_stock_min_units
            and dos >= ip.dead_stock_days_of_supply
        )
        if stocked_out:
            stockouts += 1
        if is_dead:
            dead_units += on_hand
            dead_value += value
        rows.append(
            (
                ctx.sim_date,
                sku,
                on_hand,
                int(on_order.get(sku, 0)),
                alloc,
                available,
                round(on_hand / max(1.0, per_pallet), 3),
                round(cost, 2),
                value,
                round(dos, 2),
                stocked_out,
                is_dead,
            )
        )
    ctx.conn.execute(
        "DELETE FROM ops.inventory_snapshots WHERE sim_date = ?", [ctx.sim_date]
    )
    insert_rows(
        ctx.conn,
        "ops.inventory_snapshots",
        [
            "sim_date",
            "sku",
            "on_hand_units",
            "on_order_units",
            "allocated_units",
            "available_units",
            "pallets_occupied",
            "unit_cost",
            "inventory_value",
            "days_of_supply",
            "is_stocked_out",
            "is_dead_stock",
        ],
        rows,
    )
    ctx.metrics["stockout_sku_count"] = stockouts
    ctx.metrics["inventory_value"] = round(total_value, 2)
    ctx.metrics["dead_stock_units"] = dead_units
    ctx.metrics["dead_stock_value"] = round(dead_value, 2)
