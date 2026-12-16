"""Daily allocation and fulfillment policies for order-to-cash."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from agentic_company.db.bulk import update_rows
from agentic_company.engine.context import DayContext
from agentic_company.erp.order_to_cash import (
    ReasonCode,
    _record_exception,
    fingerprint,
)
from agentic_company.erp.order_to_cash_cancellations import (
    cancel_customer_requested_orders,
)
from agentic_company.erp.order_to_cash_fulfillment import (
    dispatch_dtc,
    dispatch_wholesale,
)


def allocate_wholesale_backlog(ctx: DayContext) -> int:
    """Reserve newly available inventory against oldest wholesale demand first."""
    rows = ctx.conn.execute(
        """
        SELECT o.wholesale_order_id, i.wholesale_order_item_id, i.sku, i.qty,
               coalesce(sum(CASE WHEN a.status IN ('reserved', 'consumed')
                                 THEN a.qty ELSE 0 END), 0),
               o.requested_ship_date
        FROM wholesale.wholesale_orders o
        JOIN wholesale.wholesale_order_items i
          ON i.wholesale_order_id = o.wholesale_order_id
        LEFT JOIN ops.order_allocations a
          ON a.order_line_id = i.wholesale_order_item_id
         AND a.channel = 'wholesale'
        WHERE o.status IN ('pending', 'partially_shipped', 'open', 'partial')
        GROUP BY o.wholesale_order_id, i.wholesale_order_item_id, i.sku, i.qty,
                 o.requested_ship_date
        HAVING i.qty > coalesce(sum(CASE WHEN a.status IN ('reserved', 'consumed')
                                        THEN a.qty ELSE 0 END), 0)
        ORDER BY o.requested_ship_date, o.wholesale_order_id,
                 i.wholesale_order_item_id
        """
    ).fetchall()
    reserved_by_sku: dict[str, int] = defaultdict(int)
    inserted = 0
    for order_id, line_id, sku, ordered, allocated, _promise in rows:
        gap = int(ordered) - int(allocated)
        available = max(0, ctx.available(sku) - reserved_by_sku[sku])
        qty = min(gap, available)
        if qty <= 0:
            continue
        ordinal = ctx.conn.execute(
            "SELECT count(*) FROM ops.order_allocations WHERE order_line_id = ?",
            [line_id],
        ).fetchone()[0]
        allocation_id = (
            f"ALLOC-WS-{line_id}-{ctx.sim_date:%Y%m%d}-{int(ordinal) + 1:02d}"
        )
        ctx.conn.execute(
            "INSERT INTO ops.order_allocations "
            "(allocation_id, sim_date, channel, order_id, order_line_id, sku, "
            " location_id, qty, status, reserved_date, priority_rank, "
            " causation_type, causation_id, correlation_id) "
            "VALUES (?, ?, 'wholesale', ?, ?, ?, 'MAIN', ?, 'reserved', ?, 100, "
            "'allocation_policy', ?, ?)",
            [
                allocation_id,
                ctx.sim_date,
                order_id,
                line_id,
                sku,
                qty,
                ctx.sim_date,
                f"wholesale_backlog:{ctx.sim_date}",
                order_id,
            ],
        )
        reserved_by_sku[sku] += qty
        inserted += 1
    for sku, qty in reserved_by_sku.items():
        ctx.allocated[sku] = ctx.allocated.get(sku, 0) + qty
    return inserted


def _open_wholesale(ctx: DayContext) -> list[tuple[Any, ...]]:
    return ctx.conn.execute(
        """
        SELECT o.wholesale_order_id, o.status, o.sku, o.qty_ordered,
               coalesce(o.qty_shipped, 0), o.requested_ship_date,
               coalesce(sum(CASE WHEN a.status = 'reserved' THEN a.qty ELSE 0 END), 0),
               (SELECT coalesce(sum(s.qty), 0) FROM ops.outbound_shipments s
                WHERE s.order_id = o.wholesale_order_id
                  AND s.channel = 'wholesale' AND s.sim_date = ?)
        FROM wholesale.wholesale_orders o
        LEFT JOIN ops.order_allocations a
          ON a.order_id = o.wholesale_order_id AND a.channel = 'wholesale'
        WHERE o.status IN ('pending', 'partially_shipped', 'open', 'partial')
          AND o.requested_ship_date < ?
        GROUP BY o.wholesale_order_id, o.status, o.sku, o.qty_ordered,
                 o.qty_shipped, o.requested_ship_date
        ORDER BY o.requested_ship_date, o.wholesale_order_id
        """,
        [ctx.sim_date, ctx.sim_date],
    ).fetchall()


def record_wholesale_exceptions(ctx: DayContext) -> int:
    """Expose a missed promise once, then cancel stale unfulfilled tails."""
    count = 0
    cancellation_days = max(1, int(ctx.params.wholesale.on_time_window_days))
    for (
        order_id,
        status,
        sku,
        ordered,
        shipped,
        promise,
        reserved,
        shipped_today,
    ) in _open_wholesale(ctx):
        if int(shipped_today or 0) > 0:
            # The shipment itself carries the late-promise exception.  Do not
            # immediately cancel a partially fulfilled tail.
            continue
        outstanding = max(0, int(ordered) - int(shipped))
        days_late = (ctx.sim_date - promise).days
        missed_event_id = f"EVT-O2C-PROMISE-{order_id}"
        if (
            ctx.conn.execute(
                "SELECT 1 FROM workflow.events WHERE event_id = ?", [missed_event_id]
            ).fetchone()
            is None
        ):
            _record_exception(
                ctx.conn,
                event_id=missed_event_id,
                sim_date=ctx.sim_date,
                event_type="shipment_promise_missed",
                actor_id="fulfillment_policy",
                causation_type="schedule",
                causation_id=f"ship_promise:{order_id}",
                correlation_id=order_id,
                document_type="wholesale_order",
                document_id=order_id,
                reason=ReasonCode.PROMISE_MISSED,
                from_status=status,
                to_status=status,
                detail={
                    "fingerprint": fingerprint(
                        {
                            "order_id": order_id,
                            "requested_ship_date": promise,
                            "requested_qty": int(ordered),
                        }
                    ),
                    "channel": "wholesale",
                    "sku": sku,
                    "requested_qty": int(ordered),
                    "allocated_qty": int(reserved),
                    "shortfall_qty": outstanding,
                    "requested_ship_date": promise,
                    "days_late": days_late,
                    "order_id": order_id,
                },
            )
            count += 1
        if days_late < cancellation_days:
            continue
        allocations = ctx.conn.execute(
            "SELECT allocation_id, sku, qty FROM ops.order_allocations "
            "WHERE channel = 'wholesale' AND order_id = ? AND status = 'reserved'",
            [order_id],
        ).fetchall()
        for allocation_id, allocation_sku, qty in allocations:
            ctx.conn.execute(
                "UPDATE ops.order_allocations SET status = 'released', "
                "released_date = ? WHERE allocation_id = ? AND status = 'reserved'",
                [ctx.sim_date, allocation_id],
            )
            ctx.allocated[allocation_sku] = max(
                0, ctx.allocated.get(allocation_sku, 0) - int(qty)
            )
        ctx.conn.execute(
            "UPDATE wholesale.wholesale_orders SET status = 'cancelled', "
            "cancel_date = ? WHERE wholesale_order_id = ? "
            "AND status IN ('pending', 'partially_shipped', 'open', 'partial')",
            [ctx.sim_date, order_id],
        )
        _record_exception(
            ctx.conn,
            event_id=f"EVT-O2C-CANCEL-{order_id}",
            sim_date=ctx.sim_date,
            event_type="order_cancelled",
            actor_id="fulfillment_policy",
            causation_type="schedule",
            causation_id=f"ship_promise:{order_id}",
            correlation_id=order_id,
            document_type="wholesale_order",
            document_id=order_id,
            reason=ReasonCode.PROMISE_MISSED,
            from_status=status,
            to_status="cancelled",
            detail={
                "fingerprint": fingerprint(
                    {
                        "order_id": order_id,
                        "requested_ship_date": promise,
                        "cancel_date": ctx.sim_date,
                    }
                ),
                "channel": "wholesale",
                "sku": sku,
                "requested_qty": int(ordered),
                "allocated_qty": int(reserved),
                "shortfall_qty": outstanding,
                "requested_ship_date": promise,
                "days_late": days_late,
                "order_id": order_id,
            },
        )
        count += 1
    return count


def mark_deliveries(ctx: DayContext, channel: str) -> int:
    """Advance shipped rows to delivered when their observable estimate matures."""
    rows = ctx.conn.execute(
        "SELECT shipment_id FROM ops.outbound_shipments "
        "WHERE channel = ? AND status = 'shipped' "
        "AND expected_delivery_date <= ?",
        [channel, ctx.sim_date],
    ).fetchall()
    return update_rows(
        ctx.conn,
        "ops.outbound_shipments",
        ["status", "delivered_date"],
        "shipment_id",
        [("delivered", ctx.sim_date, shipment_id) for (shipment_id,) in rows],
    )


def run_wholesale_fulfillment(ctx: DayContext) -> None:
    mark_deliveries(ctx, "wholesale")
    allocate_wholesale_backlog(ctx)
    dispatch_wholesale(ctx)
    record_wholesale_exceptions(ctx)


def run_dtc_fulfillment(ctx: DayContext) -> None:
    mark_deliveries(ctx, "dtc")
    cancel_customer_requested_orders(ctx)
    dispatch_dtc(ctx)


__all__ = [
    "allocate_wholesale_backlog",
    "mark_deliveries",
    "record_wholesale_exceptions",
    "run_dtc_fulfillment",
    "run_wholesale_fulfillment",
]
