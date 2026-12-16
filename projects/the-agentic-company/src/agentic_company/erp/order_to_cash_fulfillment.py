"""Allocation consumption, shipment, invoicing, and shipment accounting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from zlib import crc32

from agentic_company.db.bulk import insert_rows, update_rows
from agentic_company.engine.context import DayContext
from agentic_company.engine.simtime import week_start
from agentic_company.erp.order_to_cash_accounting import (
    O2CJournalLink,
    ledger_checkpoint,
    money,
    post_o2c_batch,
    restore_ledger,
)
from agentic_company.erp.order_to_cash_chargebacks import (
    ShipmentChargebackAssessment,
    settle_shipment_chargebacks,
)
from agentic_company.erp.order_to_cash import (
    CommandResult,
    ReasonCode,
    _record_exception,
    _result,
    fingerprint,
)
from agentic_company.erp.procure_to_pay_carrier import (
    CarrierManifest,
    accrue_carrier_manifest,
)

_money = money


@dataclass(frozen=True)
class _DtcLine:
    line_id: str
    sku: str
    qty: int
    unit_price: float
    discount: float
    line_total: float
    unit_cost: float
    allocation_id: str
    causation_type: str
    causation_id: str
    correlation_id: str


@dataclass(frozen=True)
class _WholesaleAllocation:
    allocation_id: str
    order_id: str
    line_id: str
    account_id: str
    sku: str
    qty: int
    unit_price: float
    ordered_qty: int
    shipped_before: int
    requested_ship_date: Any
    terms_days: int
    fill_rate_requirement: float
    account_chargeback_rate: float
    causation_type: str
    causation_id: str
    correlation_id: str


def _state_checkpoint(
    ctx: DayContext,
) -> tuple[dict[str, int], dict[str, int], int, int, dict[str, Any]]:
    return (
        dict(ctx.on_hand),
        dict(ctx.allocated),
        ctx.ship_capacity_remaining,
        ctx.units_shipped,
        dict(ctx.metrics),
    )


def _restore_state(
    ctx: DayContext,
    checkpoint: tuple[dict[str, int], dict[str, int], int, int, dict[str, Any]],
) -> None:
    on_hand, allocated, capacity, units_shipped, metrics = checkpoint
    ctx.on_hand.clear()
    ctx.on_hand.update(on_hand)
    ctx.allocated.clear()
    ctx.allocated.update(allocated)
    ctx.ship_capacity_remaining = capacity
    ctx.units_shipped = units_shipped
    ctx.metrics.clear()
    ctx.metrics.update(metrics)


def _dtc_pending_graph(
    ctx: DayContext,
) -> tuple[
    list[tuple[Any, ...]],
    dict[str, list[_DtcLine]],
    dict[str, int],
    dict[str, int],
]:
    rows = ctx.conn.execute(
        """
        SELECT o.order_id, o.sim_date, o.customer_id, o.subtotal,
               o.discount_amount, o.shipping_revenue,
               i.order_item_id, i.sku, i.qty, i.unit_price,
               coalesce(i.discount_amount, 0), i.line_total, i.unit_cost,
               a.allocation_id, a.qty, a.causation_type, a.causation_id,
               a.correlation_id
        FROM dtc.orders o
        LEFT JOIN dtc.order_items i ON i.order_id = o.order_id
        LEFT JOIN ops.order_allocations a
          ON a.order_line_id = i.order_item_id
         AND a.order_id = o.order_id
         AND a.channel = 'dtc'
         AND a.status = 'reserved'
        WHERE o.status = 'pending'
        ORDER BY o.sim_date, o.order_id, i.order_item_id, a.allocation_id
        """
    ).fetchall()
    pending: list[tuple[Any, ...]] = []
    by_order: dict[str, list[_DtcLine]] = defaultdict(list)
    ordered_units: dict[str, int] = defaultdict(int)
    reserved_units: dict[str, int] = defaultdict(int)
    seen_orders: set[str] = set()
    seen_items: set[str] = set()
    for row in rows:
        order_id = row[0]
        if order_id not in seen_orders:
            pending.append(row[:6])
            seen_orders.add(order_id)
        line_id = row[6]
        if line_id is not None and line_id not in seen_items:
            ordered_units[order_id] += int(row[8])
            seen_items.add(line_id)
        allocation_id = row[13]
        if allocation_id is None:
            continue
        allocation_qty = int(row[14])
        reserved_units[order_id] += allocation_qty
        by_order[order_id].append(
            _DtcLine(
                line_id=line_id,
                sku=row[7],
                qty=allocation_qty,
                unit_price=float(row[9]),
                discount=float(row[10]),
                line_total=float(row[11]),
                unit_cost=float(row[12]),
                allocation_id=allocation_id,
                causation_type=row[15] or "fulfillment_policy",
                causation_id=row[16] or order_id,
                correlation_id=row[17] or order_id,
            )
        )
    return pending, by_order, dict(ordered_units), dict(reserved_units)


def dispatch_dtc(ctx: DayContext) -> list[CommandResult]:
    """Ship complete DTC orders only, consuming every reservation exactly once."""
    (
        pending,
        lines_by_order,
        ordered_units_by_order,
        reserved_units_by_order,
    ) = _dtc_pending_graph(ctx)
    if not pending:
        return []
    ledger_state = ledger_checkpoint(ctx)
    state_checkpoint = _state_checkpoint(ctx)
    results: list[CommandResult] = []
    shipment_rows: list[tuple[Any, ...]] = []
    allocation_updates: list[tuple[Any, ...]] = []
    order_updates: list[tuple[Any, ...]] = []
    links: list[O2CJournalLink] = []
    total_advance = total_discount = total_dtc_revenue = 0.0
    total_shipping_revenue = total_cogs = total_freight = 0.0

    manifest_id = f"CM-DTC-{ctx.sim_date:%Y%m%d}"
    dispatch_rng = ctx.rng("fulfillment")
    try:
        for order_id, _order_date, _customer_id, subtotal, discount, shipping in pending:
            lines = lines_by_order.get(order_id, [])
            ordered_units = ordered_units_by_order.get(order_id, 0)
            reserved_units = reserved_units_by_order.get(order_id, 0)
            if reserved_units != int(ordered_units or 0):
                results.append(
                    _result(
                        "dtc_order",
                        order_id,
                        accepted=False,
                        reason=ReasonCode.ALLOCATION_MISSING,
                        from_status="pending",
                    )
                )
                continue
            if reserved_units > ctx.ship_capacity_remaining:
                break
            required: dict[str, int] = defaultdict(int)
            for line in lines:
                required[line.sku] += line.qty
            if any(ctx.on_shelf(sku) < qty for sku, qty in required.items()):
                results.append(
                    _result(
                        "dtc_order",
                        order_id,
                        accepted=False,
                        reason=ReasonCode.INSUFFICIENT_INVENTORY,
                        from_status="pending",
                    )
                )
                continue

            order_shipping_cost = _money(
                ctx.params.dtc.outbound_ship_cost_per_order
                + 0.85 * max(0, reserved_units - 1)
            )
            shipping_remaining = _money(shipping)
            freight_remaining = order_shipping_cost
            for index, line in enumerate(lines):
                # The write date is part of the identity because rewind purges
                # shipments by sim_date. Keeping the allocation ID in the
                # suffix makes the ID unique and deterministic within the day.
                shipment_id = (
                    f"OS-{ctx.sim_date:%Y%m%d}-DTC-{line.allocation_id}"
                )
                line_shipping = (
                    shipping_remaining
                    if index == len(lines) - 1
                    else _money(float(shipping) * line.qty / max(1, reserved_units))
                )
                line_freight = (
                    freight_remaining
                    if index == len(lines) - 1
                    else _money(order_shipping_cost * line.qty / max(1, reserved_units))
                )
                shipping_remaining = _money(shipping_remaining - line_shipping)
                freight_remaining = _money(freight_remaining - line_freight)
                transit_days = dispatch_rng.randint(2, 6)
                carrier = dispatch_rng.choice(
                    ["UPS Ground", "USPS Priority", "FedEx Home"]
                )
                shipment_rows.append(
                    (
                        shipment_id,
                        ctx.sim_date,
                        order_id,
                        "dtc",
                        line.sku,
                        line.qty,
                        ctx.sim_date,
                        carrier,
                        line_freight,
                        None,
                        line.line_id,
                        line.allocation_id,
                        "shipped",
                        ctx.sim_date,
                        None,
                        line.causation_type,
                        line.causation_id,
                        line.correlation_id,
                        manifest_id,
                        ctx.sim_date + timedelta(days=transit_days),
                    )
                )
                allocation_updates.append(
                    (ctx.sim_date, shipment_id, line.allocation_id)
                )
                gross = _money(line.line_total + line.discount)
                cogs = _money(line.unit_cost * line.qty)
                advance = _money(line.line_total + line_shipping)
                links.append(
                    O2CJournalLink(
                        link_id=f"O2CL-SHIP-{shipment_id}",
                        sim_date=ctx.sim_date,
                        transition_type="dtc_shipped",
                        document_type="outbound_shipment",
                        document_id=shipment_id,
                        inventory_delta=-cogs,
                        customer_advance_delta=advance,
                        dtc_revenue_delta=-gross,
                        shipping_revenue_delta=-line_shipping,
                        discount_delta=_money(line.discount),
                        cogs_delta=cogs,
                        causation_type=line.causation_type,
                        causation_id=line.causation_id,
                        correlation_id=line.correlation_id,
                    )
                )
                total_advance += advance
                total_discount += line.discount
                total_dtc_revenue += gross
                total_shipping_revenue += line_shipping
                total_cogs += cogs
                total_freight += line_freight
                if ctx.consume(line.sku, line.qty) != line.qty:
                    raise RuntimeError(f"inventory changed while shipping {shipment_id}")
                ctx.allocated[line.sku] = max(
                    0, ctx.allocated.get(line.sku, 0) - line.qty
                )
            ctx.ship_capacity_remaining -= reserved_units
            ctx.units_shipped += reserved_units
            order_updates.append((ctx.sim_date, order_id))
            results.append(
                _result(
                    "dtc_order",
                    order_id,
                    accepted=True,
                    reason=ReasonCode.APPLIED,
                    changed=True,
                    from_status="pending",
                    to_status="shipped",
                    allocated_qty=reserved_units,
                )
            )

        if shipment_rows:
            insert_rows(
                ctx.conn,
                "ops.outbound_shipments",
                [
                    "shipment_id",
                    "sim_date",
                    "order_id",
                    "channel",
                    "sku",
                    "qty",
                    "ship_date",
                    "carrier",
                    "shipping_cost",
                    "delivered_date",
                    "order_line_id",
                    "allocation_id",
                    "status",
                    "planned_ship_date",
                    "cancelled_date",
                    "causation_type",
                    "causation_id",
                    "correlation_id",
                    "carrier_manifest_id",
                    "expected_delivery_date",
                ],
                shipment_rows,
            )
            update_rows(
                ctx.conn,
                "ops.order_allocations",
                ["consumed_date", "shipment_id", "status"],
                "allocation_id",
                [
                    (consumed_date, shipment_id, "consumed", allocation_id)
                    for consumed_date, shipment_id, allocation_id in allocation_updates
                ],
            )
            update_rows(
                ctx.conn,
                "dtc.orders",
                ["ship_date", "status"],
                "order_id",
                [
                    (ship_date, "shipped", order_id)
                    for ship_date, order_id in order_updates
                ],
            )
            post_o2c_batch(
                ctx,
                journal_kind="o2c_dtc_fulfillment_batch",
                lines=[
                    ("2150", _money(total_advance)),
                    ("4200", _money(total_discount)),
                    ("5000", _money(total_cogs)),
                    ("4000", -_money(total_dtc_revenue)),
                    ("4150", -_money(total_shipping_revenue)),
                    ("1200", -_money(total_cogs)),
                ],
                memo=f"DTC fulfillment ({len(results)} orders)",
                batch_id=f"DTC-SHIP-{ctx.sim_date:%Y%m%d}",
                links=links,
            )
            accrue_carrier_manifest(
                ctx,
                CarrierManifest(
                    manifest_id=manifest_id,
                    sim_date=ctx.sim_date,
                    channel="dtc",
                    amount=_money(total_freight),
                ),
            )
    except Exception:
        restore_ledger(ctx, ledger_state)
        _restore_state(ctx, state_checkpoint)
        raise

    shipped_orders = sum(result.changed for result in results)
    units = sum(int(row[5]) for row in shipment_rows)
    ctx.metrics["dtc_orders_shipped"] = shipped_orders
    ctx.metrics["dtc_units_shipped"] = units
    ctx.metrics["dtc_backlog_orders"] = len(pending) - shipped_orders
    ctx.metrics["dtc_revenue"] = _money(total_dtc_revenue - total_discount)
    ctx.metrics["dtc_gross_revenue"] = _money(total_dtc_revenue)
    ctx.metrics["dtc_discounts"] = _money(total_discount)
    ctx.metrics["dtc_shipping_revenue"] = _money(total_shipping_revenue)
    ctx.metrics["dtc_cogs"] = _money(total_cogs)
    ctx.bump("freight_cost", _money(total_freight))
    return results


def _wholesale_reserved(ctx: DayContext) -> list[_WholesaleAllocation]:
    """Reserved wholesale demand, in promise order, whatever its promise date.

    The dock starts picking when stock is reserved against an order, not on the
    requested date. Holding a picked order until its date idles the crew through
    the days it most needs them: a large seasonal release gets a delivery window
    to match its size, and waiting out that window before starting leaves the
    same seven days of work it always had, now with the deadline closer.
    Retailers take replenishment early; the earliest promise still ships first.
    """
    rows = ctx.conn.execute(
        """
        SELECT a.allocation_id, a.order_id, a.order_line_id, o.account_id,
               a.sku, a.qty, i.unit_price, i.qty,
               (SELECT coalesce(sum(s.qty), 0) FROM ops.outbound_shipments s
                WHERE s.order_line_id = i.wholesale_order_item_id
                  AND s.channel = 'wholesale'
                  AND s.status IN ('shipped', 'delivered')),
               o.requested_ship_date, coalesce(r.payment_terms_days, 60),
               coalesce(r.fill_rate_requirement, 0.95),
               coalesce(r.chargeback_rate, 0.02),
               a.causation_type, a.causation_id, a.correlation_id
        FROM ops.order_allocations a
        JOIN wholesale.wholesale_orders o
          ON o.wholesale_order_id = a.order_id
        JOIN wholesale.wholesale_order_items i
          ON i.wholesale_order_item_id = a.order_line_id
        JOIN wholesale.retail_accounts r ON r.account_id = o.account_id
        WHERE a.channel = 'wholesale' AND a.status = 'reserved'
          AND o.status IN ('pending', 'partially_shipped', 'open', 'partial')
        ORDER BY o.requested_ship_date, o.wholesale_order_id, a.allocation_id
        """,
    ).fetchall()
    return [
        _WholesaleAllocation(
            allocation_id=row[0],
            order_id=row[1],
            line_id=row[2],
            account_id=row[3],
            sku=row[4],
            qty=int(row[5]),
            unit_price=float(row[6]),
            ordered_qty=int(row[7]),
            shipped_before=int(row[8]),
            requested_ship_date=row[9],
            terms_days=int(row[10]),
            fill_rate_requirement=float(row[11]),
            account_chargeback_rate=float(row[12]),
            causation_type=row[13] or "fulfillment_policy",
            causation_id=row[14] or row[1],
            correlation_id=row[15] or row[1],
        )
        for row in rows
    ]


def _split_allocation(
    ctx: DayContext, allocation: _WholesaleAllocation, ship_qty: int
) -> None:
    if ship_qty >= allocation.qty:
        return
    remainder_id = f"{allocation.allocation_id}-R{ctx.sim_date:%Y%m%d}"
    ctx.conn.execute(
        "UPDATE ops.order_allocations SET qty = ? WHERE allocation_id = ? "
        "AND status = 'reserved'",
        [ship_qty, allocation.allocation_id],
    )
    ctx.conn.execute(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, "
        " location_id, qty, status, reserved_date, priority_rank, causation_type, "
        " causation_id, correlation_id, parent_allocation_id) "
        "SELECT ?, ?, channel, order_id, order_line_id, sku, location_id, ?, "
        "'reserved', reserved_date, priority_rank, causation_type, causation_id, "
        "correlation_id, allocation_id FROM ops.order_allocations "
        "WHERE allocation_id = ?",
        [
            remainder_id,
            ctx.sim_date,
            allocation.qty - ship_qty,
            allocation.allocation_id,
        ],
    )


def dispatch_wholesale(ctx: DayContext) -> list[CommandResult]:
    """Dispatch wholesale first, allowing deterministic partial shipments."""
    allocations = _wholesale_reserved(ctx)
    if not allocations:
        return []
    ledger_state = ledger_checkpoint(ctx)
    state_checkpoint = _state_checkpoint(ctx)
    results: list[CommandResult] = []
    outbound: list[tuple[Any, ...]] = []
    wholesale_shipments: list[tuple[Any, ...]] = []
    invoices: list[tuple[Any, ...]] = []
    allocation_updates: list[tuple[Any, ...]] = []
    order_shipped_delta: dict[str, int] = defaultdict(int)
    line_shipped_delta: dict[str, int] = defaultdict(int)
    retail_receipts: dict[tuple[str, str], int] = defaultdict(int)
    links: list[O2CJournalLink] = []
    chargeback_assessments: list[ShipmentChargebackAssessment] = []
    late_shipments: list[dict[str, Any]] = []
    revenue = cogs = freight = 0.0
    capacity_budget = int(
        ctx.get_metric("ship_capacity") * ctx.params.wholesale.max_capacity_share
    )

    manifest_id = f"CM-WHOLESALE-{ctx.sim_date:%Y%m%d}"
    try:
        for allocation in allocations:
            can_ship = min(
                allocation.qty,
                ctx.on_shelf(allocation.sku),
                max(0, ctx.ship_capacity_remaining),
                max(0, capacity_budget),
            )
            if can_ship <= 0:
                continue
            _split_allocation(ctx, allocation, can_ship)
            shipment_id = f"OS-WS-{allocation.allocation_id}"
            ws_shipment_id = f"WS-{allocation.allocation_id}"
            invoice_id = f"INV-{shipment_id}"
            line_revenue = _money(can_ship * allocation.unit_price)
            line_cogs = _money(can_ship * ctx.cost_of(allocation.sku))
            line_freight = _money(can_ship * 0.42)
            shipped_after = (
                allocation.shipped_before
                + line_shipped_delta[allocation.line_id]
                + can_ship
            )
            fill_rate = shipped_after / max(1, allocation.ordered_qty)
            on_time = ctx.sim_date <= allocation.requested_ship_date + timedelta(
                days=int(ctx.params.wholesale.on_time_window_days)
            )
            tracking = (
                f"TRK{crc32(f'{shipment_id}|{allocation.sku}'.encode()) % 10**10:010d}"
            )
            outbound.append(
                (
                    shipment_id,
                    ctx.sim_date,
                    allocation.order_id,
                    "wholesale",
                    allocation.sku,
                    can_ship,
                    ctx.sim_date,
                    "LTL-Freight",
                    line_freight,
                    None,
                    allocation.line_id,
                    allocation.allocation_id,
                    "shipped",
                    allocation.requested_ship_date,
                    None,
                    allocation.causation_type,
                    allocation.causation_id,
                    allocation.correlation_id,
                    manifest_id,
                    ctx.sim_date + timedelta(days=5),
                )
            )
            wholesale_shipments.append(
                (
                    ws_shipment_id,
                    ctx.sim_date,
                    allocation.order_id,
                    allocation.account_id,
                    allocation.sku,
                    can_ship,
                    ctx.sim_date,
                    "LTL-Freight",
                    tracking,
                    round(fill_rate, 4),
                    on_time,
                    shipment_id,
                    allocation.line_id,
                )
            )
            invoices.append(
                (
                    invoice_id,
                    ctx.sim_date,
                    allocation.account_id,
                    allocation.order_id,
                    ctx.sim_date,
                    ctx.sim_date + timedelta(days=allocation.terms_days),
                    allocation.terms_days,
                    line_revenue,
                    0.0,
                    0.0,
                    None,
                    0,
                    "open",
                    shipment_id,
                )
            )
            account_overlay = ctx.params.account(allocation.account_id)
            fill_requirement = (
                account_overlay.fill_rate_requirement
                if account_overlay.fill_rate_requirement >= 0
                else allocation.fill_rate_requirement
            )
            chargeback_rate = (
                account_overlay.chargeback_rate
                if account_overlay.chargeback_rate >= 0
                else allocation.account_chargeback_rate
            )
            chargeback_assessments.append(
                ShipmentChargebackAssessment(
                    shipment_id=shipment_id,
                    invoice_id=invoice_id,
                    order_id=allocation.order_id,
                    account_id=allocation.account_id,
                    invoice_amount=line_revenue,
                    unit_price=allocation.unit_price,
                    ordered_qty=allocation.ordered_qty,
                    shipped_qty_after=shipped_after,
                    fill_rate_requirement=fill_requirement,
                    account_chargeback_rate=chargeback_rate,
                    days_late=(
                        ctx.sim_date - allocation.requested_ship_date
                    ).days,
                    causation_id=shipment_id,
                    correlation_id=allocation.correlation_id,
                )
            )
            if not on_time:
                late_shipments.append(
                    {
                        "shipment_id": shipment_id,
                        "order_id": allocation.order_id,
                        "allocation_id": allocation.allocation_id,
                        "sku": allocation.sku,
                        "qty": can_ship,
                        "promise": allocation.requested_ship_date,
                        "days_late": (ctx.sim_date - allocation.requested_ship_date).days,
                        "causation_type": allocation.causation_type,
                        "causation_id": allocation.causation_id,
                        "correlation_id": allocation.correlation_id,
                    }
                )
            allocation_updates.append(
                (ctx.sim_date, shipment_id, allocation.allocation_id)
            )
            order_shipped_delta[allocation.order_id] += can_ship
            line_shipped_delta[allocation.line_id] += can_ship
            retail_receipts[(allocation.account_id, allocation.sku)] += can_ship
            links.append(
                O2CJournalLink(
                    link_id=f"O2CL-SHIP-{shipment_id}",
                    sim_date=ctx.sim_date,
                    transition_type="wholesale_shipped",
                    document_type="outbound_shipment",
                    document_id=shipment_id,
                    ar_delta=line_revenue,
                    inventory_delta=-line_cogs,
                    wholesale_revenue_delta=-line_revenue,
                    cogs_delta=line_cogs,
                    causation_type=allocation.causation_type,
                    causation_id=allocation.causation_id,
                    correlation_id=allocation.correlation_id,
                )
            )
            revenue += line_revenue
            cogs += line_cogs
            freight += line_freight
            if ctx.consume(allocation.sku, can_ship) != can_ship:
                raise RuntimeError(f"inventory changed while shipping {shipment_id}")
            ctx.allocated[allocation.sku] = max(
                0, ctx.allocated.get(allocation.sku, 0) - can_ship
            )
            ctx.ship_capacity_remaining -= can_ship
            ctx.units_shipped += can_ship
            capacity_budget -= can_ship

        if outbound:
            insert_rows(
                ctx.conn,
                "ops.outbound_shipments",
                [
                    "shipment_id",
                    "sim_date",
                    "order_id",
                    "channel",
                    "sku",
                    "qty",
                    "ship_date",
                    "carrier",
                    "shipping_cost",
                    "delivered_date",
                    "order_line_id",
                    "allocation_id",
                    "status",
                    "planned_ship_date",
                    "cancelled_date",
                    "causation_type",
                    "causation_id",
                    "correlation_id",
                    "carrier_manifest_id",
                    "expected_delivery_date",
                ],
                outbound,
            )
            insert_rows(
                ctx.conn,
                "wholesale.wholesale_shipments",
                [
                    "shipment_id",
                    "sim_date",
                    "wholesale_order_id",
                    "account_id",
                    "sku",
                    "qty_shipped",
                    "ship_date",
                    "carrier",
                    "tracking_number",
                    "fill_rate",
                    "was_on_time",
                    "outbound_shipment_id",
                    "wholesale_order_item_id",
                ],
                wholesale_shipments,
            )
            insert_rows(
                ctx.conn,
                "finance.ar_invoices",
                [
                    "invoice_id",
                    "sim_date",
                    "account_id",
                    "wholesale_order_id",
                    "invoice_date",
                    "due_date",
                    "terms_days",
                    "amount",
                    "amount_paid",
                    "amount_credited",
                    "paid_date",
                    "days_outstanding",
                    "status",
                    "shipment_id",
                ],
                invoices,
            )
            for late in late_shipments:
                _record_exception(
                    ctx.conn,
                    event_id=f"EVT-O2C-LATE-{late['shipment_id']}",
                    sim_date=ctx.sim_date,
                    event_type="shipment_promise_missed",
                    actor_id="fulfillment_policy",
                    causation_type=late["causation_type"],
                    causation_id=late["causation_id"],
                    correlation_id=late["correlation_id"],
                    document_type="outbound_shipment",
                    document_id=late["shipment_id"],
                    reason=ReasonCode.PROMISE_MISSED,
                    from_status="planned",
                    to_status="shipped",
                    detail={
                        "fingerprint": fingerprint(late),
                        "channel": "wholesale",
                        "sku": late["sku"],
                        "requested_qty": late["qty"],
                        "allocated_qty": late["qty"],
                        "shortfall_qty": 0,
                        "requested_ship_date": late["promise"],
                        "days_late": late["days_late"],
                        "allocation_id": late["allocation_id"],
                        "shipment_id": late["shipment_id"],
                        "order_id": late["order_id"],
                    },
                )
            ctx.conn.executemany(
                "UPDATE ops.order_allocations SET status = 'consumed', "
                "consumed_date = ?, shipment_id = ? "
                "WHERE allocation_id = ? AND status = 'reserved'",
                allocation_updates,
            )
            for order_id, shipped_delta in sorted(order_shipped_delta.items()):
                row = ctx.conn.execute(
                    "SELECT qty_ordered, coalesce(qty_shipped, 0), status "
                    "FROM wholesale.wholesale_orders WHERE wholesale_order_id = ?",
                    [order_id],
                ).fetchone()
                total_shipped = int(row[1]) + shipped_delta
                status = "shipped" if total_shipped >= int(row[0]) else "partially_shipped"
                ctx.conn.execute(
                    "UPDATE wholesale.wholesale_orders SET qty_shipped = ?, "
                    "status = ?, actual_ship_date = ? WHERE wholesale_order_id = ?",
                    [total_shipped, status, ctx.sim_date, order_id],
                )
                results.append(
                    _result(
                        "wholesale_order",
                        order_id,
                        accepted=True,
                        reason=ReasonCode.APPLIED,
                        changed=True,
                        from_status=row[2],
                        to_status=status,
                        allocated_qty=shipped_delta,
                    )
                )
            _add_retail_receipts(ctx, retail_receipts)
            post_o2c_batch(
                ctx,
                journal_kind="o2c_wholesale_fulfillment_batch",
                lines=[
                    ("1100", _money(revenue)),
                    ("5000", _money(cogs)),
                    ("4100", -_money(revenue)),
                    ("1200", -_money(cogs)),
                ],
                memo=f"wholesale fulfillment ({len(outbound)} shipments)",
                batch_id=f"WS-SHIP-{ctx.sim_date:%Y%m%d}",
                links=links,
            )
            accrue_carrier_manifest(
                ctx,
                CarrierManifest(
                    manifest_id=manifest_id,
                    sim_date=ctx.sim_date,
                    channel="wholesale",
                    amount=_money(freight),
                ),
            )
            settle_shipment_chargebacks(ctx, chargeback_assessments)
    except Exception:
        restore_ledger(ctx, ledger_state)
        _restore_state(ctx, state_checkpoint)
        raise

    ctx.metrics["wholesale_revenue"] = _money(revenue)
    ctx.metrics["wholesale_cogs"] = _money(cogs)
    ctx.late_shipments += len(late_shipments)
    ctx.bump("freight_cost", _money(freight))
    return results


def _add_retail_receipts(
    ctx: DayContext, receipts: dict[tuple[str, str], int]
) -> None:
    if not receipts:
        return
    rows = [
        (week_start(ctx.sim_date), account_id, sku, qty)
        for (account_id, sku), qty in sorted(receipts.items())
    ]
    ctx.conn.executemany(
        """
        INSERT INTO wholesale.retail_sellthrough_weekly
            (week_start_date, account_id, sku, units_sold, units_on_hand,
             weeks_of_supply, sell_through_pct, doors_reporting)
        VALUES (?, ?, ?, 0, ?, 0, 0, 0)
        ON CONFLICT (week_start_date, account_id, sku)
        DO UPDATE SET units_on_hand =
            coalesce(units_on_hand, 0) + excluded.units_on_hand
        """,
        rows,
    )


__all__ = ["dispatch_dtc", "dispatch_wholesale"]
