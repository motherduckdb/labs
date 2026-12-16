"""Arrival-to-receipt physical processing for procure-to-pay."""

from __future__ import annotations

from datetime import timedelta

from agentic_company.engine.context import DayContext
from agentic_company.engine.supplier_quality import (
    qc_detected_defect_rate,
    quality_scores,
)
from agentic_company.engine.warehouse import order_receiving_rows
from agentic_company.erp.audit import record_event
from agentic_company.state import append_run_log
from agentic_company.erp.procure_to_pay import (
    CommandResult,
    GoodsReceived,
    ReasonCode,
    StructuralViolation,
    _audit,
    _insert_bill,
)


def receive_containers(ctx: DayContext) -> list[CommandResult]:
    """Receive arrived containers in warehouse-directed priority order."""
    # Imported lazily to keep the daily scheduler and this physical handler
    # from forming an import cycle; the module is fully initialized by call time.
    from agentic_company.erp.procure_to_pay_daily import goods_received

    rows = ctx.conn.execute(
        "SELECT c.container_id, c.po_id, c.demurrage_days, c.demurrage_cost, "
        "p.sku, c.shipped_qty, p.unit_cost, p.supplier_id, "
        "coalesce((SELECT min(r.po_request_id) FROM ops.po_requests r "
        "WHERE r.po_id = c.po_id), c.po_id), "
        "coalesce((SELECT sum(r.qty_received + r.qty_damaged) FROM ops.po_receipts r "
        "WHERE r.container_id = c.container_id), 0) "
        "FROM ops.inbound_containers c JOIN ops.purchase_orders p ON p.po_id = c.po_id "
        "WHERE c.status = 'arrived' ORDER BY c.arrival_date, c.container_id"
    ).fetchall()
    rows, priority_result = order_receiving_rows(ctx, rows)
    priority_decision_id = str(priority_result["decision_id"])
    if priority_decision_id != "none":
        document_id = f"RECEIVING-PRIORITY-{priority_decision_id}"
        event_id = (
            f"EVT-P2P-{document_id}-{ctx.sim_date:%Y%m%d}"
        )
        outcome = str(priority_result["outcome"])
        record_event(
            ctx.conn,
            event_id=event_id,
            sim_date=ctx.sim_date,
            workflow="procure_to_pay",
            event_type="receiving_priority_ruling",
            actor_type="agent",
            actor_id=str(priority_result["actor_role"]),
            causation_type="agent_decision",
            causation_id=priority_decision_id,
            correlation_id=priority_decision_id,
            document_type="warehouse_plan",
            document_id=document_id,
            from_status="requested",
            to_status={
                "accepted": "applied",
                "rejected": "rejected",
                "skipped": "skipped",
            }[outcome],
            outcome=outcome,
            reason_code=str(priority_result["reason"]),
            detail={
                "priority_mode": priority_result["mode"],
                "requested_skus": priority_result["requested_skus"],
                "satisfied_skus": priority_result["satisfied_skus"],
                "fallback_mode": priority_result["fallback_mode"],
                "applied_skus": priority_result["applied_skus"],
                "ordered_container_ids": priority_result[
                    "ordered_container_ids"
                ],
            },
        )
        append_run_log(
            ctx.conn,
            ctx.sim_date,
            (
                "INFO"
                if priority_result["outcome"] == "accepted"
                else "WARN"
            ),
            "engine.warehouse",
            f"receiving priority {priority_result['outcome']}",
            {
                "decision_id": priority_decision_id,
                "mode": priority_result["mode"],
                "reason": priority_result["reason"],
                "requested_skus": priority_result["requested_skus"],
                "satisfied_skus": priority_result["satisfied_skus"],
                "fallback_mode": priority_result["fallback_mode"],
                "ordered_containers": priority_result[
                    "ordered_container_ids"
                ],
                "ordered_skus": priority_result["applied_skus"],
                "receive_capacity": ctx.receive_capacity_remaining,
                "pallet_headroom": round(
                    max(
                        0.0,
                        ctx.get_metric(
                            "warehouse_pallet_capacity",
                            ctx.params.warehouse.pallet_capacity,
                        )
                        - ctx.pallets_used(),
                    ),
                    2,
                ),
            },
        )
    rng = ctx.rng("receiving")
    quality_by_supplier = quality_scores(ctx.conn)
    pallets_used = ctx.pallets_used()
    results: list[CommandResult] = []
    demurrage_total = 0.0
    seq = ctx.conn.execute(
        "SELECT count(*) FROM ops.po_receipts WHERE sim_date = ?", [ctx.sim_date]
    ).fetchone()[0]
    for (
        container_id,
        po_id,
        demurrage_days,
        demurrage_cost,
        sku,
        qty,
        _unit_cost,
        supplier_id,
        correlation_id,
        already,
    ) in rows:
        remaining = int(qty) - int(already)
        if remaining <= 0:
            raise StructuralViolation(
                f"arrived container {container_id} has no remaining quantity"
            )
        info = ctx.skus.get(sku)
        per_pallet = (
            info.units_per_pallet(ctx.params.warehouse.units_per_pallet)
            if info
            else ctx.params.warehouse.units_per_pallet
        )
        headroom = max(
            0.0,
            ctx.get_metric("warehouse_pallet_capacity", ctx.params.warehouse.pallet_capacity)
            - pallets_used,
        )
        can_receive = min(
            remaining,
            ctx.receive_capacity_remaining,
            int(headroom * per_pallet),
        )
        if can_receive <= 0:
            daily = ctx.params.warehouse.demurrage_per_container_per_day
            bill_id = f"AP-DEM-{container_id}-{ctx.sim_date:%Y%m%d}"
            _insert_bill(
                ctx,
                bill_id=bill_id,
                vendor_type="demurrage",
                supplier_id=supplier_id,
                ref_type="container",
                ref_id=container_id,
                due_date=ctx.sim_date + timedelta(days=21),
                amount=daily,
            )
            ctx.conn.execute(
                "UPDATE ops.inbound_containers SET demurrage_days = ?, "
                "demurrage_cost = ? WHERE container_id = ? AND status = 'arrived'",
                [
                    int(demurrage_days or 0) + 1,
                    round(float(demurrage_cost or 0) + daily, 2),
                    container_id,
                ],
            )
            ctx.ledger.post(
                "demurrage",
                [("6320", daily), ("2000", -daily)],
                memo=f"demurrage on {container_id}",
                ref_type="supplier_bill",
                ref_id=bill_id,
                causation_type="schedule",
                causation_id=f"warehouse_capacity:{ctx.sim_date}",
                correlation_id=correlation_id,
            )
            _audit(
                ctx.conn,
                event_id=f"EVT-P2P-RECEIPT-BLOCKED-{container_id}-{ctx.sim_date:%Y%m%d}",
                sim_date=ctx.sim_date,
                event_type="goods_receipt_blocked",
                actor_type="system",
                actor_id="warehouse_capacity",
                causation_type="policy",
                causation_id="receiving_capacity",
                correlation_id=correlation_id,
                document_type="container",
                document_id=container_id,
                accepted=False,
                reason=ReasonCode.RECEIVING_CAPACITY_EXCEEDED,
                from_status="arrived",
                to_status="arrived",
                detail={"demurrage_bill_id": bill_id, "amount": daily},
            )
            demurrage_total += daily
            continue
        # Inbound QC is the detection half of the supplier's latent defect rate:
        # what it rejects here never reaches a customer. The undetected half
        # ships and returns as a `defective` return weeks later.
        defect_rate = qc_detected_defect_rate(
            ctx.params, supplier_id, quality_by_supplier
        )
        damaged = sum(
            1 for _ in range(min(can_receive, 4000)) if rng.random() < defect_rate
        )
        if can_receive > 4000:
            damaged = int(round(can_receive * defect_rate))
        seq += 1
        result = goods_received(
            ctx,
            GoodsReceived(
                event_id=f"EVT-P2P-RECEIPT-{ctx.sim_date:%Y%m%d}-{seq:04d}",
                sim_date=ctx.sim_date,
                receipt_id=f"RCP-{ctx.sim_date:%Y%m%d}-{seq:04d}",
                container_id=container_id,
                qty_received=can_receive - damaged,
                qty_damaged=damaged,
                correlation_id=correlation_id,
            ),
        )
        results.append(result)
        pallets_used += can_receive / max(1.0, per_pallet)
    if demurrage_total > 0:
        ctx.bump("demurrage_cost", demurrage_total)
    return results
