"""Pre-shipment DTC cancellation and captured-cash refund."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from agentic_company.engine.context import DayContext
from agentic_company.erp.order_to_cash import (
    CommandResult,
    ReasonCode,
    StructuralViolation,
    _record_exception,
    _result,
    fingerprint,
)
from agentic_company.erp.order_to_cash_accounting import (
    O2CJournalLink,
    flush_journal_links,
    ledger_checkpoint,
    money,
    post_o2c_batch,
    restore_ledger,
)

TRANSITION_TYPE = "dtc_cancelled_refunded"


@dataclass(frozen=True)
class CancelDtcOrder:
    command_id: str
    sim_date: date
    order_id: str
    actor_id: str = "customer_service"
    causation_type: str = "customer_cancellation"
    causation_id: str | None = None
    correlation_id: str | None = None


def _cause(
    command: CancelDtcOrder, original_correlation_id: str | None
) -> tuple[str, str, str]:
    return (
        command.causation_type,
        command.causation_id or command.command_id,
        command.correlation_id or original_correlation_id or command.order_id,
    )


def _credit_id(command: CancelDtcOrder) -> str:
    return f"CC-DTC-CANCEL-{command.order_id}"


def _event_id(command: CancelDtcOrder) -> str:
    return f"EVT-O2C-DTC-CANCEL-{command.command_id}"


def _order(
    ctx: DayContext, order_id: str
) -> tuple[Any, ...]:
    row = ctx.conn.execute(
        "SELECT o.sim_date, o.customer_id, o.channel, o.subtotal, "
        "o.shipping_revenue, o.tax, o.total, o.status, o.cancel_date, "
        "o.capture_receipt_id, r.correlation_id "
        "FROM dtc.orders o LEFT JOIN finance.customer_receipts r "
        "ON r.receipt_id = o.capture_receipt_id WHERE o.order_id = ?",
        [order_id],
    ).fetchone()
    if row is None or row[9] is None:
        raise StructuralViolation(
            f"DTC order {order_id} has no captured checkout to cancel"
        )
    return row


def _expected_event_detail(
    command: CancelDtcOrder,
    channel: str,
    requested_qty: int,
) -> dict[str, Any]:
    return {
        "fingerprint": fingerprint(command),
        "channel": channel,
        "requested_qty": requested_qty,
        "allocated_qty": requested_qty,
        "shortfall_qty": 0,
        "order_id": command.order_id,
    }


def _assert_replay(
    ctx: DayContext,
    command: CancelDtcOrder,
    order: tuple[Any, ...],
    requested_qty: int,
) -> CommandResult:
    # A simulation day may defer link persistence to batch all O2C postings.
    # Replay validation needs the just-created cancellation link to be visible.
    flush_journal_links(ctx)
    credit_id = _credit_id(command)
    cause = _cause(command, order[10])
    expected_credit = (
        command.sim_date,
        command.sim_date,
        "dtc_order",
        command.order_id,
        "pending",
        "cancelled",
        order[1],
        command.order_id,
        "cash_refund",
        money(order[6]),
        money(order[5]),
        "posted",
        *cause,
    )
    credit = ctx.conn.execute(
        "SELECT sim_date, credit_date, source_type, source_id, "
        "source_from_status, source_to_status, customer_id, order_id, "
        "credit_type, amount, tax_amount, status, causation_type, causation_id, "
        "correlation_id, journal_id FROM finance.customer_credits "
        "WHERE credit_id = ?",
        [credit_id],
    ).fetchone()
    if credit is None:
        raise StructuralViolation(
            f"cancelled DTC order {command.order_id} lacks refund credit"
        )
    normalized_credit = (
        *credit[:9],
        money(credit[9]),
        money(credit[10]),
        *credit[11:15],
    )
    if normalized_credit != expected_credit:
        raise ValueError(f"DTC cancellation credit collision: {credit_id}")
    event = ctx.conn.execute(
        "SELECT sim_date, event_type, actor_type, actor_id, causation_type, "
        "causation_id, correlation_id, document_type, document_id, from_status, "
        "to_status, outcome, reason_code, detail FROM workflow.events "
        "WHERE event_id = ?",
        [_event_id(command)],
    ).fetchone()
    detail = (
        json.loads(event[13]) if event and isinstance(event[13], str)
        else event[13] if event else None
    )
    expected_event = (
        command.sim_date,
        "order_cancelled",
        "system" if command.causation_type != "command" else "agent",
        command.actor_id,
        *cause,
        "dtc_order",
        command.order_id,
        "pending",
        "cancelled",
        "exception",
        ReasonCode.CUSTOMER_CANCELLED.value,
        _expected_event_detail(command, order[2], requested_qty),
    )
    if event is None or (*event[:13], detail) != expected_event:
        raise ValueError(
            f"DTC cancellation event collision: {_event_id(command)}"
        )
    allocation = ctx.conn.execute(
        "SELECT count(*), coalesce(sum(qty), 0), "
        "count(*) FILTER (WHERE status = 'released' AND released_date = ? "
        "AND consumed_date IS NULL AND shipment_id IS NULL) "
        "FROM ops.order_allocations WHERE channel = 'dtc' AND order_id = ?",
        [command.sim_date, command.order_id],
    ).fetchone()
    if (
        order[7] != "cancelled"
        or order[8] != command.sim_date
        or int(allocation[0]) == 0
        or int(allocation[1]) != requested_qty
        or int(allocation[2]) != int(allocation[0])
    ):
        raise StructuralViolation(
            f"DTC cancellation replay disagrees with order {command.order_id}"
        )
    link = ctx.conn.execute(
        "SELECT journal_id, cash_delta, customer_advance_delta, "
        "tax_payable_delta, causation_type, causation_id, correlation_id "
        "FROM finance.o2c_journal_links WHERE transition_type = ? "
        "AND document_type = 'customer_credit' AND document_id = ?",
        [TRANSITION_TYPE, credit_id],
    ).fetchone()
    expected_link = (
        credit[15],
        -money(order[6]),
        money(order[3] + order[4]),
        money(order[5]),
        *cause,
    )
    normalized_link = (
        (
            link[0],
            money(link[1]),
            money(link[2]),
            money(link[3]),
            *link[4:],
        )
        if link
        else None
    )
    if normalized_link != expected_link:
        raise StructuralViolation(
            f"DTC cancellation {command.order_id} lacks exact accounting link"
        )
    return _result(
        "dtc_order",
        command.order_id,
        accepted=True,
        reason=ReasonCode.IDEMPOTENT_REPLAY,
        from_status="cancelled",
        to_status="cancelled",
    )


def cancel_dtc_orders(
    ctx: DayContext, commands: Iterable[CancelDtcOrder]
) -> list[CommandResult]:
    """Cancel pending, unshipped captured orders and refund the captured total."""
    batch = list(commands)
    if not batch:
        return []
    if any(command.sim_date != ctx.sim_date for command in batch):
        raise ValueError("DTC cancellation date must match the active simulation day")
    if len({command.order_id for command in batch}) != len(batch):
        raise StructuralViolation("duplicate DTC order cancellation in one batch")
    if len({_event_id(command) for command in batch}) != len(batch):
        raise StructuralViolation("duplicate DTC cancellation command in one batch")

    prepared: list[
        tuple[CancelDtcOrder, tuple[Any, ...], list[tuple[str, str, int]], int]
    ] = []
    results: list[CommandResult] = []
    for command in batch:
        order = _order(ctx, command.order_id)
        lines = ctx.conn.execute(
            "SELECT i.order_item_id, i.sku, i.qty FROM dtc.order_items i "
            "WHERE i.order_id = ? ORDER BY i.order_item_id",
            [command.order_id],
        ).fetchall()
        requested_qty = sum(int(line[2]) for line in lines)
        if requested_qty <= 0:
            raise StructuralViolation(
                f"DTC order {command.order_id} has no order lines"
            )
        event_exists = ctx.conn.execute(
            "SELECT detail FROM workflow.events WHERE event_id = ?",
            [_event_id(command)],
        ).fetchone()
        if event_exists is not None:
            event_detail = (
                json.loads(event_exists[0])
                if isinstance(event_exists[0], str)
                else event_exists[0]
            )
            if (
                not isinstance(event_detail, dict)
                or event_detail.get("fingerprint") != fingerprint(command)
            ):
                raise ValueError(
                    f"DTC cancellation event collision: {_event_id(command)}"
                )
        credit_exists = ctx.conn.execute(
            "SELECT 1 FROM finance.customer_credits WHERE credit_id = ?",
            [_credit_id(command)],
        ).fetchone()
        if order[7] == "cancelled" or event_exists or credit_exists:
            results.append(
                _assert_replay(ctx, command, order, requested_qty)
            )
            continue
        if order[7] != "pending":
            raise StructuralViolation(
                f"DTC order {command.order_id} cannot be cancelled from {order[7]}"
            )
        if ctx.conn.execute(
            "SELECT 1 FROM ops.outbound_shipments WHERE channel = 'dtc' "
            "AND order_id = ? LIMIT 1",
            [command.order_id],
        ).fetchone():
            raise StructuralViolation(
                f"DTC order {command.order_id} already has a shipment"
            )
        allocations = ctx.conn.execute(
            "SELECT allocation_id, sku, qty FROM ops.order_allocations "
            "WHERE channel = 'dtc' AND order_id = ? AND status = 'reserved' "
            "ORDER BY allocation_id",
            [command.order_id],
        ).fetchall()
        if (
            len(allocations) != len(lines)
            or sum(int(row[2]) for row in allocations) != requested_qty
        ):
            raise StructuralViolation(
                f"DTC order {command.order_id} lacks complete reservations"
            )
        prepared.append((command, order, allocations, requested_qty))

    checkpoint = ledger_checkpoint(ctx)
    allocation_before = dict(ctx.allocated)
    links: list[O2CJournalLink] = []
    refund_total = advance_total = tax_total = 0.0
    try:
        for command, order, allocations, requested_qty in prepared:
            cause = _cause(command, order[10])
            credit_id = _credit_id(command)
            ctx.conn.execute(
                "UPDATE dtc.orders SET status = 'cancelled', cancel_date = ? "
                "WHERE order_id = ? AND status = 'pending'",
                [command.sim_date, command.order_id],
            )
            ctx.conn.executemany(
                "UPDATE ops.order_allocations SET status = 'released', "
                "released_date = ? WHERE allocation_id = ? AND status = 'reserved'",
                [(command.sim_date, row[0]) for row in allocations],
            )
            for _allocation_id, sku, qty in allocations:
                ctx.allocated[sku] = max(
                    0, ctx.allocated.get(sku, 0) - int(qty)
                )
            ctx.conn.execute(
                "INSERT INTO finance.customer_credits "
                "(credit_id, sim_date, credit_date, source_type, source_id, "
                "source_from_status, source_to_status, customer_id, order_id, "
                "credit_type, amount, tax_amount, status, causation_type, "
                "causation_id, correlation_id) "
                "VALUES (?, ?, ?, 'dtc_order', ?, 'pending', 'cancelled', ?, ?, "
                "'cash_refund', ?, ?, 'posted', ?, ?, ?)",
                [
                    credit_id,
                    command.sim_date,
                    command.sim_date,
                    command.order_id,
                    order[1],
                    command.order_id,
                    money(order[6]),
                    money(order[5]),
                    *cause,
                ],
            )
            _record_exception(
                ctx.conn,
                event_id=_event_id(command),
                sim_date=command.sim_date,
                event_type="order_cancelled",
                actor_id=command.actor_id,
                causation_type=cause[0],
                causation_id=cause[1],
                correlation_id=cause[2],
                document_type="dtc_order",
                document_id=command.order_id,
                reason=ReasonCode.CUSTOMER_CANCELLED,
                from_status="pending",
                to_status="cancelled",
                detail=_expected_event_detail(command, order[2], requested_qty),
            )
            amount = money(order[6])
            tax = money(order[5])
            advance = money(order[3] + order[4])
            refund_total += amount
            advance_total += advance
            tax_total += tax
            links.append(
                O2CJournalLink(
                    link_id=f"O2CL-CREDIT-{credit_id}",
                    sim_date=command.sim_date,
                    transition_type=TRANSITION_TYPE,
                    document_type="customer_credit",
                    document_id=credit_id,
                    cash_delta=-amount,
                    customer_advance_delta=advance,
                    tax_payable_delta=tax,
                    causation_type=cause[0],
                    causation_id=cause[1],
                    correlation_id=cause[2],
                )
            )
            results.append(
                _result(
                    "dtc_order",
                    command.order_id,
                    accepted=True,
                    reason=ReasonCode.CUSTOMER_CANCELLED,
                    changed=True,
                    from_status="pending",
                    to_status="cancelled",
                )
            )
        if links:
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_dtc_cancellation_batch",
                lines=[
                    ("2150", money(advance_total)),
                    ("2200", money(tax_total)),
                    ("1000", -money(refund_total)),
                ],
                memo=f"DTC pre-shipment cancellations ({len(links)} orders)",
                batch_id=f"DTC-CANCEL-{batch[0].sim_date:%Y%m%d}",
                links=links,
                cash_bucket="cash_in_dtc",
            )
            ctx.conn.executemany(
                "UPDATE finance.customer_credits SET journal_id = ? "
                "WHERE credit_id = ?",
                [(journal_id, link.document_id) for link in links],
            )
    except Exception:
        restore_ledger(ctx, checkpoint)
        ctx.allocated.clear()
        ctx.allocated.update(allocation_before)
        raise
    return results


def cancel_customer_requested_orders(ctx: DayContext) -> list[CommandResult]:
    """Sample same-day customer requests, then use the canonical cancellation."""
    rate = max(
        0.0, min(1.0, float(ctx.params.dtc.pre_shipment_cancellation_rate))
    )
    if rate <= 0:
        return []
    rows = ctx.conn.execute(
        "SELECT order_id FROM dtc.orders "
        "WHERE sim_date = ? AND status = 'pending' AND ship_date IS NULL "
        "ORDER BY order_id",
        [ctx.sim_date],
    ).fetchall()
    rng = ctx.rng("dtc_pre_shipment_cancellations")
    commands = [
        CancelDtcOrder(
            command_id=f"CANCEL-{ctx.sim_date:%Y%m%d}-{order_id}",
            sim_date=ctx.sim_date,
            order_id=order_id,
            actor_id="customer",
            causation_type="customer_cancellation",
            causation_id=f"customer_request:{order_id}",
            correlation_id=order_id,
        )
        for (order_id,) in rows
        if rng.random() < rate
    ]
    results = cancel_dtc_orders(ctx, commands)
    ctx.metrics["dtc_orders_cancelled"] = sum(
        result.changed for result in results
    )
    return results


__all__ = [
    "CancelDtcOrder",
    "TRANSITION_TYPE",
    "cancel_customer_requested_orders",
    "cancel_dtc_orders",
]
