"""P2P-adjacent management controls that mutate inventory or PO state.

These commands are deliberately separate from the daily physical scheduler:
the scheduler decides when controls run, while this module owns their typed,
auditable state transitions.
"""

from __future__ import annotations

from math import ceil

import duckdb

from agentic_company.agents import otb
from agentic_company.config import Settings
from agentic_company.engine.context import DayContext
from agentic_company.engine.demand_signal import trailing_daily_demand
from agentic_company.engine.operational_visibility import (
    demand_evidence_daily_floor,
    inbound_pipeline_units_by_sku,
    open_wholesale_units_by_sku,
)
from agentic_company.erp import procure_to_pay_otb_records as otb_records
from agentic_company.erp import procure_to_pay_release_policy as release_policy
from agentic_company.erp.audit import record_event
from agentic_company.erp.procure_to_pay import (
    DEPOSIT_ACCOUNT,
    CancelPurchaseOrder,
    CommandResult,
    ExpeditePurchaseOrder,
    InventoryPolicyUpdate,
    LiquidateInventory,
    ReasonCode,
    StructuralViolation,
    _audit,
    _correlation,
    _detail,
    _fingerprint,
    _reject,
    _replay_result,
    _result,
)


def apply_inventory_policy_update(
    conn: duckdb.DuckDBPyConnection,
    event: InventoryPolicyUpdate,
) -> CommandResult:
    """Validate one SKU policy attempt before capacity can accept or defer it."""
    fingerprint = _fingerprint(event)
    replay = _replay_result(
        conn,
        event.event_id,
        event_type="inventory_policy_updated",
        causation_id=event.event_id,
        document_type="inventory_policy",
        document_id=event.sku,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = conn.execute(
        "SELECT coalesce(is_active, true), discontinued_date "
        "FROM catalog.skus WHERE sku = ?",
        [event.sku],
    ).fetchone()
    reason = None
    if row is None:
        reason = ReasonCode.UNKNOWN_SKU
    elif not bool(row[0]) or (
        row[1] is not None and row[1] <= event.sim_date
    ):
        reason = ReasonCode.INACTIVE_SKU
    detail = _detail(
        fingerprint,
        sku=event.sku,
        fifo_rank=event.capacity_fifo_rank,
        workload=event.capacity_workload,
        capacity=event.capacity,
        utilization_pct=event.capacity_utilization_pct,
    )
    if reason is not None:
        return _reject(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="inventory_policy_updated",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=event.correlation_id,
            document_type="inventory_policy",
            document_id=event.sku,
            reason=reason,
            from_status="requested",
            detail=detail,
        )
    if event.defer_for_capacity:
        record_event(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            workflow="procure_to_pay",
            event_type="inventory_policy_updated",
            actor_type="system",
            actor_id="supply_capacity",
            causation_type="capacity_policy",
            causation_id=event.event_id,
            correlation_id=event.correlation_id,
            document_type="inventory_policy",
            document_id=event.sku,
            from_status="requested",
            to_status="deferred",
            outcome="deferred",
            reason_code=ReasonCode.DEFERRED_CAPACITY.value,
            detail=detail,
        )
        return CommandResult(
            document_type="inventory_policy",
            document_id=event.sku,
            outcome="deferred",
            reason_code=ReasonCode.DEFERRED_CAPACITY,
            changed=False,
            from_status="requested",
            to_status="deferred",
        )
    _audit(
        conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="inventory_policy_updated",
        actor_type="agent",
        actor_id=event.actor_id,
        causation_type="agent_decision",
        causation_id=event.event_id,
        correlation_id=event.correlation_id,
        document_type="inventory_policy",
        document_id=event.sku,
        accepted=True,
        reason=ReasonCode.APPLIED,
        from_status="requested",
        to_status="applied",
        detail=detail,
    )
    return _result(
        "inventory_policy",
        event.sku,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status="requested",
        to_status="applied",
    )


def _operational_inventory_reserve(ctx: DayContext, sku: str) -> int:
    """Units an active SKU must retain until ordinary replenishment can react.

    The rate is trailing *ordered* units, never shipped ones: shipments are
    censored by the stock that happened to be on hand, so during a fill-rate
    collapse a shipment-based reserve shrinks toward its fallback exactly when
    the SKU most needs protecting from a salvage-recovery liquidation. The
    same demand-evidence floor the dead-stock flag uses then raises the rate
    for open wholesale backlog and placed shelf, and the whole reserve is
    floored at the open backlog itself — units a retailer has already bought
    are not excess, whatever the reorder-point arithmetic says.
    """
    info = ctx.skus.get(sku)
    if info is None or not info.sellable_on(ctx.sim_date):
        return 0
    daily_demand = trailing_daily_demand(
        ctx.conn, ctx.sim_date, days=28, sku=sku
    ).get(sku, 0.0)
    open_units = open_wholesale_units_by_sku(ctx.conn)
    floor = demand_evidence_daily_floor(
        ctx.conn, ctx.sim_date, ctx.params, open_units=open_units
    ).get(sku, 0.0)
    daily_demand = max(daily_demand, floor)
    if daily_demand <= 0:
        daily_demand = 0.5 * max(0.2, info.demand_index)
    supply = ctx.params.supply
    reorder_point = supply.reorder_point_units_by_sku.get(sku)
    if reorder_point is None:
        reorder_point = daily_demand * supply.reorder_point_days
    safety_stock = supply.safety_stock_units_by_sku.get(sku, 0.0)
    reserve = max(0, ceil(float(reorder_point) + float(safety_stock)))
    return max(reserve, open_units.get(sku, 0))


def _inbound_pipeline_units(ctx: DayContext, sku: str) -> int:
    """Units still committed inbound on open purchase orders for one SKU."""
    return inbound_pipeline_units_by_sku(ctx.conn).get(sku, 0)


def liquidate_inventory(
    ctx: DayContext, event: LiquidateInventory
) -> CommandResult:
    """Dispose of true excess without stripping an active SKU below its reserve.

    A SKU with an open inbound pipeline is refused outright: paying to import
    units of a SKU while writing the same SKU off at salvage recovery is not a
    disposition, it is a round trip through Inventory Shrinkage. The coherent
    plan cancels the inbound PO first — cancellations run before liquidations
    within the same supply plan — so the gate is a sequencing rule, not a dead
    end.
    """
    correlation_id = _correlation(event.correlation_id, event.sku)
    fingerprint = _fingerprint(event)
    document_id = f"LIQ-{event.sim_date:%Y%m%d}-{event.event_id}"
    replay = _replay_result(
        ctx.conn,
        event.event_id,
        event_type="inventory_liquidation",
        causation_id=event.event_id,
        document_type="inventory_disposition",
        document_id=document_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay

    info = ctx.skus.get(event.sku)
    reason = None
    if info is None:
        reason = ReasonCode.UNKNOWN_SKU
    elif event.sim_date != ctx.sim_date:
        reason = ReasonCode.ILLEGAL_STATE
    elif event.qty <= 0:
        reason = ReasonCode.NON_POSITIVE_QUANTITY
    elif event.discount_pct is not None:
        reason = ReasonCode.AGENT_PRICING_NOT_ALLOWED
    elif ctx.cost_of(event.sku) <= 0:
        reason = ReasonCode.NON_POSITIVE_COST

    inbound_units = (
        _inbound_pipeline_units(ctx, event.sku) if reason is None else 0
    )
    if reason is None and inbound_units > 0:
        reason = ReasonCode.INBOUND_PIPELINE_OPEN

    available = ctx.available(event.sku) if reason is None else 0
    reserve = (
        _operational_inventory_reserve(ctx, event.sku)
        if reason is None
        else 0
    )
    liquidatable = min(
        available,
        max(0, int(ctx.on_hand.get(event.sku, 0)) - reserve),
    )
    if reason is None and available <= 0:
        reason = ReasonCode.NO_AVAILABLE_INVENTORY
    elif reason is None and liquidatable <= 0:
        reason = ReasonCode.OPERATIONAL_RESERVE_PROTECTED
    if reason is not None:
        return _reject(
            ctx.conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="inventory_liquidation",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="inventory_disposition",
            document_id=document_id,
            reason=reason,
            detail=_detail(
                fingerprint,
                sku=event.sku,
                approved_qty=event.qty,
                qty=0,
                requested_discount_pct=event.discount_pct,
                reserve_qty=reserve,
                inbound_pipeline_units=inbound_units,
            ),
        )

    applied_qty = min(event.qty, liquidatable)
    if applied_qty == event.qty:
        applied_reason = ReasonCode.APPLIED
    elif liquidatable < min(event.qty, available):
        applied_reason = ReasonCode.OPERATIONAL_RESERVE_PROTECTED
    else:
        applied_reason = ReasonCode.PARTIALLY_APPLIED
    unit_cost = ctx.cost_of(event.sku)
    carrying_value = round(applied_qty * unit_cost, 2)
    recovery_pct = float(ctx.params.inventory.liquidation_recovery_pct)
    proceeds = round(carrying_value * recovery_pct, 2)
    if proceeds > carrying_value:
        raise StructuralViolation(
            f"liquidation {document_id} proceeds {proceeds} exceed "
            f"carrying value {carrying_value}"
        )
    write_down = round(carrying_value - proceeds, 2)
    taken = ctx.consume(event.sku, applied_qty)
    if taken != applied_qty:
        raise StructuralViolation(
            f"liquidation {document_id} consumed {taken} of {applied_qty} units"
        )
    lines = [("1000", proceeds), ("1200", -carrying_value)]
    if write_down > 0:
        lines.append(("5100", write_down))
    ctx.ledger.post(
        "inventory_liquidation",
        lines,
        memo=(
            f"liquidated {applied_qty} x {event.sku}; recovered "
            f"{recovery_pct:.0%} of ${carrying_value:,.2f} carrying value"
        ),
        ref_type="inventory_disposition",
        ref_id=document_id,
        cash_bucket="cash_in_inventory_liquidation",
        causation_type="agent_decision",
        causation_id=event.event_id,
        correlation_id=correlation_id,
    )
    ctx.bump("liquidation_units", applied_qty)
    ctx.bump("liquidation_proceeds", proceeds)
    ctx.bump("liquidation_write_down", write_down)
    ctx.bump("liquidation_gain", 0.0)
    _audit(
        ctx.conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="inventory_liquidation",
        actor_type="agent",
        actor_id=event.actor_id,
        causation_type="agent_decision",
        causation_id=event.event_id,
        correlation_id=correlation_id,
        document_type="inventory_disposition",
        document_id=document_id,
        accepted=True,
        reason=applied_reason,
        to_status=(
            "applied"
            if applied_reason == ReasonCode.APPLIED
            else "partially_applied"
        ),
        detail=_detail(
            fingerprint,
            sku=event.sku,
            approved_qty=event.qty,
            qty=applied_qty,
            amount=proceeds,
            # Carrying value uses the moving-average cost at full precision.
            # Preserve that basis in the audit event so the commit gate can
            # reproduce the rounded journal total for large quantities.
            unit_cost=unit_cost,
            carrying_value=carrying_value,
            proceeds=proceeds,
            write_down=write_down,
            gain=0.0,
            recovery_pct=round(recovery_pct, 4),
            pricing_source="erp_salvage_policy",
            reserve_qty=reserve,
        ),
    )
    return _result(
        "inventory_disposition",
        document_id,
        accepted=True,
        reason=applied_reason,
        changed=True,
        to_status=(
            "applied"
            if applied_reason == ReasonCode.APPLIED
            else "partially_applied"
        ),
    )


def cancel_purchase_order(
    ctx: DayContext, event: CancelPurchaseOrder
) -> CommandResult:
    """Cancel an unshipped PO and write off any supplier deposit retained."""
    correlation_id = _correlation(event.correlation_id, event.po_id)
    fingerprint = _fingerprint(event)
    replay = _replay_result(
        ctx.conn,
        event.event_id,
        event_type="purchase_order_cancelled",
        causation_id=event.event_id,
        document_type="purchase_order",
        document_id=event.po_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = ctx.conn.execute(
        "SELECT status, deposit_amount, coalesce((SELECT sum(shipped_qty) "
        "FROM ops.inbound_containers WHERE po_id = ?), 0) "
        "FROM ops.purchase_orders WHERE po_id = ?",
        [event.po_id, event.po_id],
    ).fetchone()
    if row is None:
        return _reject(
            ctx.conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="purchase_order_cancelled",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            reason=ReasonCode.UNKNOWN_PURCHASE_ORDER,
            detail=_detail(fingerprint, po_id=event.po_id),
        )
    status, deposit, shipped_qty = row
    reason = None
    if event.sim_date != ctx.sim_date:
        reason = ReasonCode.ILLEGAL_STATE
    elif status != "in_production":
        reason = ReasonCode.ILLEGAL_STATE
    elif shipped_qty > 0:
        reason = ReasonCode.PO_HAS_SHIPPED_UNITS
    if reason is not None:
        return _reject(
            ctx.conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="purchase_order_cancelled",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint, po_id=event.po_id),
        )
    deposit = round(float(deposit or 0.0), 2)
    ctx.conn.execute(
        "UPDATE ops.purchase_orders SET status = 'cancelled' "
        "WHERE po_id = ? AND status = 'in_production'",
        [event.po_id],
    )
    if deposit > 0:
        ctx.ledger.post(
            "po_cancellation_write_down",
            [("5100", deposit), (DEPOSIT_ACCOUNT, -deposit)],
            memo=f"forfeited deposit on cancelled {event.po_id}",
            ref_type="purchase_order",
            ref_id=event.po_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=correlation_id,
        )
    ctx.bump("po_cancelled_count")
    ctx.bump("po_cancelled_deposit_write_down", deposit)
    _audit(
        ctx.conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="purchase_order_cancelled",
        actor_type="agent",
        actor_id=event.actor_id,
        causation_type="agent_decision",
        causation_id=event.event_id,
        correlation_id=correlation_id,
        document_type="purchase_order",
        document_id=event.po_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        from_status="in_production",
        to_status="cancelled",
        detail=_detail(fingerprint, po_id=event.po_id, amount=deposit),
    )
    return _result(
        "purchase_order",
        event.po_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status="in_production",
        to_status="cancelled",
    )


def expedite_purchase_order(
    conn: duckdb.DuckDBPyConnection,
    event: ExpeditePurchaseOrder,
    *,
    settings: Settings,
) -> CommandResult:
    """Upgrade one exact, unshipped ocean PO to air inside delegated economics."""
    correlation_id = _correlation(event.correlation_id, event.po_id)
    fingerprint = _fingerprint(event)
    replay = _replay_result(
        conn,
        event.event_id,
        event_type="purchase_order_expedited",
        causation_id=event.event_id,
        document_type="purchase_order",
        document_id=event.po_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = conn.execute(
        "SELECT status, freight_mode, coalesce(freight_cost, 0), "
        "expected_ship_date, expected_arrival_date, sku, qty "
        "FROM ops.purchase_orders WHERE po_id = ?",
        [event.po_id],
    ).fetchone()
    if row is None:
        return _reject(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="purchase_order_expedited",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            reason=ReasonCode.UNKNOWN_PURCHASE_ORDER,
            detail=_detail(
                fingerprint,
                po_id=event.po_id,
                request_fingerprint=event.request_fingerprint,
            ),
        )
    (
        status,
        prior_mode,
        prior_cost,
        expected_ship,
        prior_arrival,
        sku,
        qty,
    ) = row
    target_cost = round(float(event.target_freight_cost), 2)
    prior_cost = round(float(prior_cost or 0), 2)
    premium = round(target_cost - prior_cost, 2)
    reason = None
    if status != "in_production":
        reason = ReasonCode.ILLEGAL_STATE
    elif prior_mode == "air":
        reason = ReasonCode.ALREADY_AIR_FREIGHT
    elif prior_mode != "ocean":
        reason = ReasonCode.OUTSIDE_POLICY
    elif target_cost <= 0 or premium <= 0:
        reason = ReasonCode.NON_POSITIVE_COST
    elif (
        expected_ship is None
        or prior_arrival is None
        or event.target_arrival_date <= expected_ship
        or event.target_arrival_date >= prior_arrival
    ):
        reason = ReasonCode.OUTSIDE_POLICY
    elif premium > max(0.0, event.delegated_air_premium_limit) + 0.005:
        reason = ReasonCode.INSUFFICIENT_AUTHORITY
    elif (
        premium > max(0.0, event.available_open_to_buy) + 0.005
        and not otb.is_advisory(settings)
    ):
        # An advisory envelope does not refuse the upgrade. The premium still has
        # to fit delegated air authority above, and the exposure guardrails below
        # still price it against cash.
        reason = ReasonCode.OPEN_TO_BUY_EXCEEDED
    if reason is not None:
        return _reject(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="purchase_order_expedited",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            reason=reason,
            from_status=str(prior_mode or status),
            detail=_detail(
                fingerprint,
                po_id=event.po_id,
                amount=max(0.0, premium),
                prior_freight_mode=prior_mode,
                prior_freight_cost=prior_cost,
                prior_arrival_date=prior_arrival,
                new_freight_mode="air",
                new_freight_cost=target_cost,
                new_arrival_date=event.target_arrival_date,
                request_fingerprint=event.request_fingerprint,
            ),
        )
    guardrail_detail: dict[str, object] = {}
    guardrail = release_policy.evaluate_existing_expedite_guardrails(
        conn,
        settings,
        sim_date=event.sim_date,
        po_id=event.po_id,
        sku=str(sku),
        qty=int(qty or 0),
        target_arrival=event.target_arrival_date,
        premium=premium,
    )
    guardrail_detail = guardrail.detail
    if guardrail.reason is not None:
        return _reject(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="purchase_order_expedited",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="agent_decision",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            reason=guardrail.reason,
            from_status=str(prior_mode),
            detail=_detail(
                fingerprint,
                **guardrail_detail,
                prior_freight_mode=prior_mode,
                prior_freight_cost=prior_cost,
                new_freight_mode="air",
                new_freight_cost=target_cost,
                request_fingerprint=event.request_fingerprint,
            )
        )
    if event.defer_for_capacity:
        detail = _detail(
            fingerprint,
            po_id=event.po_id,
            amount=max(0.0, premium),
            prior_freight_mode=prior_mode,
            prior_freight_cost=prior_cost,
            prior_arrival_date=prior_arrival,
            new_freight_mode="air",
            new_freight_cost=target_cost,
            new_arrival_date=event.target_arrival_date,
            fifo_rank=event.capacity_fifo_rank,
            workload=event.capacity_workload,
            capacity=event.capacity,
            utilization_pct=event.capacity_utilization_pct,
            request_fingerprint=event.request_fingerprint,
            **guardrail_detail,
        )
        record_event(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            workflow="procure_to_pay",
            event_type="purchase_order_expedited",
            actor_type="system",
            actor_id="supply_capacity",
            causation_type="capacity_policy",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            from_status="ocean",
            to_status="ocean",
            outcome="deferred",
            reason_code=ReasonCode.DEFERRED_CAPACITY.value,
            detail=detail,
        )
        return CommandResult(
            document_type="purchase_order",
            document_id=event.po_id,
            outcome="deferred",
            reason_code=ReasonCode.DEFERRED_CAPACITY,
            changed=False,
            from_status="ocean",
            to_status="ocean",
        )

    # Read before the write: the envelope reading is month-to-date released
    # spend, and the freight cost this is about to raise is part of it.
    overage_detail = otb_records.advisory_expedite_overage(
        conn, settings, sim_date=event.sim_date, premium=premium
    )
    conn.execute(
        "UPDATE ops.purchase_orders SET freight_mode = 'air', freight_cost = ?, "
        "expected_arrival_date = ? WHERE po_id = ? "
        "AND status = 'in_production' AND freight_mode = 'ocean'",
        [target_cost, event.target_arrival_date, event.po_id],
    )
    _audit(
        conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="purchase_order_expedited",
        actor_type="agent",
        actor_id=event.actor_id,
        causation_type="agent_decision",
        causation_id=event.event_id,
        correlation_id=correlation_id,
        document_type="purchase_order",
        document_id=event.po_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        from_status="ocean",
        to_status="air",
        detail=_detail(
            fingerprint,
            po_id=event.po_id,
            amount=premium,
            prior_freight_mode=prior_mode,
            prior_freight_cost=prior_cost,
            prior_arrival_date=prior_arrival,
            new_freight_mode="air",
            new_freight_cost=target_cost,
            new_arrival_date=event.target_arrival_date,
            request_fingerprint=event.request_fingerprint,
            **guardrail_detail,
        ),
    )
    if overage_detail:
        # After the guardrails, because an upgrade the exposure or arrival gate
        # refused is not spend the company made.
        otb_records.record_advisory_overage(
            conn,
            sim_date=event.sim_date,
            document_type="purchase_order",
            document_id=event.po_id,
            detail=overage_detail,
        )
    return _result(
        "purchase_order",
        event.po_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status="ocean",
        to_status="air",
    )
