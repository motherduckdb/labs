"""Deterministic DTC return demand routed through the O2C lifecycle owner."""

from __future__ import annotations

from datetime import date, timedelta
from zlib import crc32

from agentic_company.engine.context import DayContext
from agentic_company.engine.supplier_quality import sku_escaped_defect_rates
from agentic_company.erp.order_to_cash_returns import (
    ReceiveReturn,
    RequestReturn,
    ResolveReturn,
    receive_returns,
    request_returns,
    resolve_returns,
)


def run_day(ctx: DayContext) -> None:
    _generate_returns(ctx)

# ---------------------------------------------------------------- returns


def _generate_returns(ctx: DayContext) -> None:
    rp = ctx.params.returns
    lag_min = max(1, int(rp.lag_days_mean - rp.lag_days_spread / 2))
    lag_max = max(lag_min, int(rp.lag_days_mean + rp.lag_days_spread / 2))
    window_start = ctx.sim_date - timedelta(days=lag_max)
    window_end = ctx.sim_date - timedelta(days=lag_min)

    # First load only the two fields needed to decide which line's deterministic
    # return lag lands today. The window contains roughly two weeks of orders;
    # fetching the full order/customer/catalog graph for every line made the
    # late-run cost grow with demand even though most rows are discarded.
    candidates = ctx.conn.execute(
        """
        SELECT i.order_item_id, sh.delivered_date
        FROM dtc.order_items i
        JOIN dtc.orders o ON o.order_id = i.order_id
        JOIN ops.outbound_shipments sh
          ON sh.order_line_id = i.order_item_id AND sh.channel = 'dtc'
         AND sh.status = 'delivered'
        WHERE sh.delivered_date >= ? AND sh.delivered_date <= ?
          AND o.status = 'shipped'
        ORDER BY i.order_item_id
        """,
        [window_start, window_end],
    ).fetchall()
    eligible_ids = [
        order_item_id
        for order_item_id, delivered_date in candidates
        if (ctx.sim_date - delivered_date).days
        == lag_min + crc32(order_item_id.encode()) % (lag_max - lag_min + 1)
    ]
    if not eligible_ids:
        return

    rows = ctx.conn.execute(
        """
        SELECT i.order_item_id, i.order_id, i.sku, i.qty, i.line_total,
               i.discount_amount, coalesce(i.tax_amount, 0), o.customer_id,
               coalesce(p.category, 'accessories'), sh.delivered_date,
               sh.shipment_id, coalesce(o.ship_date, sh.delivered_date)
        FROM dtc.order_items i
        JOIN dtc.orders o ON o.order_id = i.order_id
        JOIN ops.outbound_shipments sh
          ON sh.order_line_id = i.order_item_id AND sh.channel = 'dtc'
         AND sh.status = 'delivered'
        LEFT JOIN catalog.skus s ON s.sku = i.sku
        LEFT JOIN catalog.products p ON p.product_id = s.product_id
        WHERE i.order_item_id IN (SELECT unnest(?::VARCHAR[]))
          AND sh.delivered_date >= ? AND sh.delivered_date <= ?
          AND o.status = 'shipped'
        ORDER BY i.order_item_id
        """,
        [eligible_ids, window_start, window_end],
    ).fetchall()
    if not rows:
        return

    rng = ctx.rng("returns")
    # A lenient refund policy raises the accepted-return rate.
    leniency_adjust = (rp.policy_leniency - 0.5) * rp.leniency_rate_span
    # Defects inbound QC missed. This is what makes a bad factory visible to the
    # customer: it raises the SKU's return rate on top of the taste-and-fit
    # baseline, and it is the whole source of the `defective` reason label.
    # Priced as of the day each line left the building, not today. These units
    # were picked off the shelf as it stood then, so a container that discharged
    # while they were in transit has no say in whether they were defective.
    escaped_defects: dict[date, dict[str, float]] = {}
    cohorts: dict[date, set[str]] = {}
    for row in rows:
        cohorts.setdefault(row[11], set()).add(row[2])
    for shipped_on, cohort_skus in sorted(cohorts.items()):
        escaped_defects[shipped_on] = sku_escaped_defect_rates(
            ctx, cohort_skus, as_of=shipped_on
        )
    defective_units = 0
    requests: list[RequestReturn] = []
    receipts: list[ReceiveReturn] = []
    resolutions: list[ResolveReturn] = []
    refund_total = 0.0
    returned_units = 0
    seq = 0

    for (
        order_item_id,
        order_id,
        sku,
        qty,
        line_total,
        discount_amount,
        tax_amount,
        customer_id,
        category,
        delivered_date,
        shipment_id,
        shipped_on,
    ) in rows:
        base = rp.rate_by_category.get(category, rp.base_rate)
        merchandise = float(line_total or 0.0)
        discount_depth = float(discount_amount or 0.0) / max(
            0.01, merchandise + float(discount_amount or 0.0)
        )
        baseline = (
            base * (1.0 + rp.discount_buyer_uplift * discount_depth) + leniency_adjust
        )
        baseline = max(0.0, min(0.6, baseline))
        defect_component = escaped_defects[shipped_on].get(sku, 0.0)
        rate = min(0.6, baseline + defect_component)
        # Each unit is an independent chance to come back.
        returned = sum(1 for _ in range(int(qty)) if rng.random() < rate)
        if returned <= 0:
            continue

        # The defective share of returns is the quality-driven component's share
        # of the total rate, so it moves with the supplier instead of sitting at
        # a flat label rate.
        is_defect = rate > 0 and rng.random() < defect_component / rate
        reason = (
            "defective"
            if is_defect
            else rng.choice(["didnt_fit", "not_as_described", "changed_mind", "arrived_late"])
        )
        merchandise_refund = round(merchandise / max(1, int(qty)) * returned, 2)
        tax_refund = round(float(tax_amount or 0.0) / max(1, int(qty)) * returned, 2)
        refund = round(merchandise_refund + tax_refund, 2)
        restocked = (not is_defect) and rng.random() < rp.restock_share

        seq += 1
        return_id = f"RET-{ctx.sim_date:%Y%m%d}-{seq:05d}"
        requests.append(
            RequestReturn(
                command_id=f"REQUEST-{return_id}",
                sim_date=ctx.sim_date,
                return_id=return_id,
                order_id=order_id,
                order_item_id=order_item_id,
                shipment_id=shipment_id,
                qty=returned,
                reason=reason,
                causation_type="returns_policy",
                causation_id=f"return_window:{order_item_id}:{ctx.sim_date}",
                correlation_id=order_id,
            )
        )
        receipts.append(
            ReceiveReturn(
                command_id=f"RECEIVE-{return_id}",
                sim_date=ctx.sim_date,
                return_id=return_id,
                accepted_qty=returned,
                restock=restocked,
                causation_type="physical_event",
                causation_id=f"return_receipt:{return_id}",
                correlation_id=order_id,
            )
        )
        resolutions.append(
            ResolveReturn(
                command_id=f"REFUND-{return_id}",
                sim_date=ctx.sim_date,
                return_id=return_id,
                resolution="refunded",
                refund_amount=refund,
                tax_amount=tax_refund,
                causation_type="returns_policy",
                causation_id=f"return_ruling:{return_id}",
                correlation_id=order_id,
            )
        )
        refund_total += refund
        returned_units += returned
        ctx.ticket_seeds.append(
            {
                "category": "return" if not is_defect else "defect",
                "customer_id": customer_id,
                "order_id": order_id,
                "weight": ctx.params.support.tickets_per_return,
            }
        )
        if is_defect:
            ctx.defect_units += returned
            defective_units += returned

    if not requests:
        return

    request_returns(ctx, requests)
    receive_returns(ctx, receipts)
    resolve_returns(ctx, resolutions)
    ctx.metrics["returns_count"] = len(requests)
    ctx.metrics["returns_units"] = returned_units
    ctx.metrics["returns_defective_units"] = defective_units
    ctx.metrics["returns_refunds"] = round(refund_total, 2)
