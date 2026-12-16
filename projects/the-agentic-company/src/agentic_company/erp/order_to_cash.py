"""Order-to-cash acceptance and reservation.

DTC reserves complete baskets; wholesale records demand separately from
fulfillment. Batch APIs keep GL volume proportional to days rather than orders.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields, is_dataclass
from datetime import date
from enum import StrEnum
from hashlib import sha256
from typing import Any, Iterable

import duckdb

from agentic_company.db.bulk import insert_rows, update_rows
from agentic_company.engine.context import DayContext
from agentic_company.erp.audit import record_event
from agentic_company.erp.order_to_cash_accounting import O2CJournalLink, post_o2c_batch
from agentic_company.erp.order_to_cash_accounting import ledger_checkpoint as _ledger_checkpoint
from agentic_company.erp.order_to_cash_accounting import money as _money
from agentic_company.erp.order_to_cash_accounting import restore_ledger as _restore_ledger

WORKFLOW = "order_to_cash"
ORDER_STATES = frozenset({"pending", "partially_shipped", "shipped", "cancelled"})
ALLOCATION_STATES = frozenset({"reserved", "consumed", "released"})


class ReasonCode(StrEnum):
    """Stable reasons returned by O2C commands and material exceptions."""

    APPLIED = "applied"
    IDEMPOTENT_REPLAY = "idempotent_replay"
    UNKNOWN_CUSTOMER = "unknown_customer"
    UNKNOWN_ACCOUNT = "unknown_account"
    UNKNOWN_SKU = "unknown_sku"
    INACTIVE_SKU = "inactive_sku"
    NON_POSITIVE_QUANTITY = "non_positive_quantity"
    INVALID_AMOUNT = "invalid_amount"
    DUPLICATE_DOCUMENT = "duplicate_document"
    INSUFFICIENT_INVENTORY = "insufficient_inventory"
    ILLEGAL_STATE = "illegal_state"
    ALLOCATION_MISSING = "allocation_missing"
    CAPACITY_EXCEEDED = "capacity_exceeded"
    PROMISE_MISSED = "promise_missed"
    CUSTOMER_CANCELLED = "customer_cancelled"


class StructuralViolation(RuntimeError):
    """The persisted O2C graph represents an impossible business state."""


@dataclass(frozen=True)
class CommandResult:
    document_type: str
    document_id: str
    outcome: str
    reason_code: ReasonCode
    changed: bool
    from_status: str | None = None
    to_status: str | None = None
    allocated_qty: int = 0
    shortfall_qty: int = 0

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"


@dataclass(frozen=True)
class OrderLine:
    sku: str
    qty: int
    unit_price: float
    discount_amount: float = 0.0
    unit_cost: float | None = None
    tax_amount: float = 0.0


@dataclass(frozen=True)
class DtcCheckout:
    command_id: str
    sim_date: date
    order_id: str
    customer_id: str
    channel: str
    lines: tuple[OrderLine, ...]
    shipping_revenue: float
    tax: float
    processing_fee: float
    promo_code: str | None = None
    actor_id: str = "checkout"
    causation_type: str = "customer_checkout"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class WholesaleOrder:
    command_id: str
    sim_date: date
    order_id: str
    account_id: str
    lines: tuple[OrderLine, ...]
    requested_ship_date: date
    actor_id: str = "retailer_replenishment"
    causation_type: str = "retailer_order"
    causation_id: str | None = None
    correlation_id: str | None = None


def _fingerprint_json_default(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name) for field in fields(value)}
    return str(value)


def fingerprint(value: object) -> str:
    # Let json traverse nested dataclasses directly. `asdict` recursively deep
    # copied every checkout and line before serialization; this emits the same
    # canonical object without the extra allocation/copy pass.
    canonical = json.dumps(
        value,
        default=_fingerprint_json_default,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(canonical.encode()).hexdigest()


def _result(
    document_type: str,
    document_id: str,
    *,
    accepted: bool,
    reason: ReasonCode,
    changed: bool = False,
    from_status: str | None = None,
    to_status: str | None = None,
    allocated_qty: int = 0,
    shortfall_qty: int = 0,
) -> CommandResult:
    return CommandResult(
        document_type=document_type,
        document_id=document_id,
        outcome="accepted" if accepted else "rejected",
        reason_code=reason,
        changed=changed,
        from_status=from_status,
        to_status=to_status,
        allocated_qty=allocated_qty,
        shortfall_qty=shortfall_qty,
    )


def _rejected_event_reason(
    conn: duckdb.DuckDBPyConnection,
    event_id: str,
    expected_fingerprint: str,
) -> ReasonCode | None:
    row = conn.execute(
        "SELECT reason_code, detail FROM workflow.events WHERE event_id = ?", [event_id]
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[1]) if isinstance(row[1], str) else row[1]
    if not isinstance(detail, dict) or detail.get("fingerprint") != expected_fingerprint:
        raise ValueError(f"workflow event ID collision with different payload: {event_id}")
    try:
        return ReasonCode(row[0])
    except ValueError as exc:
        raise StructuralViolation(
            f"workflow event {event_id} has unknown reason code {row[0]!r}"
        ) from exc


def _record_exception(
    conn: duckdb.DuckDBPyConnection,
    *,
    event_id: str,
    sim_date: date,
    event_type: str,
    actor_id: str,
    causation_type: str,
    causation_id: str,
    correlation_id: str,
    document_type: str,
    document_id: str,
    reason: ReasonCode,
    from_status: str | None = None,
    to_status: str | None = None,
    detail: dict[str, Any],
) -> None:
    record_event(
        conn,
        event_id=event_id,
        sim_date=sim_date,
        workflow=WORKFLOW,
        event_type=event_type,
        actor_type="system" if causation_type != "command" else "agent",
        actor_id=actor_id,
        causation_type=causation_type,
        causation_id=causation_id,
        correlation_id=correlation_id,
        document_type=document_type,
        document_id=document_id,
        from_status=from_status,
        to_status=to_status,
        outcome="rejected" if event_type == "checkout_rejected" else "exception",
        reason_code=reason.value,
        detail=detail,
    )


def _line_reason(
    conn: duckdb.DuckDBPyConnection,
    line: OrderLine,
    catalog_state: dict[str, bool] | None = None,
) -> ReasonCode | None:
    if catalog_state is None:
        row = conn.execute(
            "SELECT coalesce(is_active, true) FROM catalog.skus WHERE sku = ?",
            [line.sku],
        ).fetchone()
        active = None if row is None else bool(row[0])
    else:
        active = catalog_state.get(line.sku)
    if active is None:
        return ReasonCode.UNKNOWN_SKU
    if not active:
        return ReasonCode.INACTIVE_SKU
    if line.qty <= 0:
        return ReasonCode.NON_POSITIVE_QUANTITY
    if (
        line.unit_price < 0
        or line.discount_amount < 0
        or line.tax_amount < 0
        or (line.unit_cost is not None and line.unit_cost < 0)
        or line.discount_amount > line.unit_price * line.qty
    ):
        return ReasonCode.INVALID_AMOUNT
    return None


def _validate_lines(
    conn: duckdb.DuckDBPyConnection,
    lines: tuple[OrderLine, ...],
    catalog_state: dict[str, bool] | None = None,
) -> ReasonCode | None:
    if not lines:
        return ReasonCode.NON_POSITIVE_QUANTITY
    seen: set[str] = set()
    for line in lines:
        if line.sku in seen:
            return ReasonCode.DUPLICATE_DOCUMENT
        seen.add(line.sku)
        reason = _line_reason(conn, line, catalog_state)
        if reason is not None:
            return reason
    return None


def _dtc_replay(
    conn: duckdb.DuckDBPyConnection, command: DtcCheckout
) -> CommandResult | None:
    row = conn.execute(
        "SELECT customer_id, channel, subtotal, discount_amount, shipping_revenue, "
        "tax, total, promo_code, status, capture_receipt_id, acceptance_fingerprint "
        "FROM dtc.orders "
        "WHERE order_id = ?",
        [command.order_id],
    ).fetchone()
    if row is None:
        event_id = f"EVT-O2C-CHECKOUT-{command.command_id}"
        prior_reason = _rejected_event_reason(conn, event_id, fingerprint(command))
        if prior_reason is not None:
            return _result(
                "dtc_order",
                command.order_id,
                accepted=False,
                reason=prior_reason,
            )
        return None
    expected_receipt = f"CR-DTC-{command.command_id}"
    if row[10] != fingerprint(command):
        raise ValueError(
            f"DTC checkout command/document collision with different payload: "
            f"{command.command_id}/{command.order_id}"
        )
    items = conn.execute(
        "SELECT sku, qty, unit_price, discount_amount, unit_cost, "
        "coalesce(tax_amount, 0) FROM dtc.order_items WHERE order_id = ? ORDER BY sku",
        [command.order_id],
    ).fetchall()
    expected_items = sorted(
        (
            line.sku,
            line.qty,
            _money(line.unit_price),
            _money(line.discount_amount),
            _money(
                line.unit_cost
                if line.unit_cost is not None
                else conn.execute(
                    "SELECT coalesce(unit_cost, 0) FROM catalog.skus WHERE sku = ?",
                    [line.sku],
                ).fetchone()[0]
            ),
            _money(line.tax_amount),
        )
        for line in command.lines
    )
    gross = _money(sum(line.unit_price * line.qty for line in command.lines))
    discount = _money(sum(line.discount_amount for line in command.lines))
    subtotal = _money(gross - discount)
    total = _money(subtotal + command.shipping_revenue + command.tax)
    actual_header = (
        row[0],
        row[1],
        _money(row[2]),
        _money(row[3]),
        _money(row[4]),
        _money(row[5]),
        _money(row[6]),
        row[7],
        row[9],
    )
    expected_header = (
        command.customer_id,
        command.channel,
        subtotal,
        discount,
        _money(command.shipping_revenue),
        _money(command.tax),
        total,
        command.promo_code,
        expected_receipt,
    )
    receipt = conn.execute(
        "SELECT amount, processing_fee, causation_type, causation_id, correlation_id "
        "FROM finance.customer_receipts WHERE receipt_id = ?",
        [expected_receipt],
    ).fetchone()
    expected_cause = command.causation_id or command.command_id
    expected_correlation = command.correlation_id or command.order_id
    expected_receipt_row = (
        total,
        _money(command.processing_fee),
        command.causation_type,
        expected_cause,
        expected_correlation,
    )
    actual_receipt = (
        (
            _money(receipt[0]),
            _money(receipt[1]),
            receipt[2],
            receipt[3],
            receipt[4],
        )
        if receipt
        else None
    )
    normalized_items = [
        (sku, int(qty), _money(price), _money(discount), _money(cost), _money(tax))
        for sku, qty, price, discount, cost, tax in items
    ]
    if (
        actual_header != expected_header
        or normalized_items != expected_items
        or actual_receipt != expected_receipt_row
    ):
        raise ValueError(
            f"DTC checkout command/document collision with different payload: "
            f"{command.command_id}/{command.order_id}"
        )
    return _result(
        "dtc_order",
        command.order_id,
        accepted=True,
        reason=ReasonCode.IDEMPOTENT_REPLAY,
        from_status=row[8],
        to_status=row[8],
        allocated_qty=sum(line.qty for line in command.lines),
    )


def accept_dtc_checkouts(
    ctx: DayContext, commands: Iterable[DtcCheckout]
) -> list[CommandResult]:
    """Accept complete baskets, reserve stock, capture cash, and post one batch."""
    command_list = list(commands)
    if not command_list:
        return []
    checkpoint = _ledger_checkpoint(ctx)
    new_commands: list[DtcCheckout] = []
    results: list[CommandResult] = []
    reserved_delta: dict[str, int] = {}
    order_rows: list[tuple[Any, ...]] = []
    item_rows: list[tuple[Any, ...]] = []
    allocation_rows: list[tuple[Any, ...]] = []
    receipt_rows: list[tuple[Any, ...]] = []
    # The callee owns replay safety.  A caller cannot assert that the day's
    # command set is fresh and accidentally bypass collision detection.
    existing_ids = {
        row[0] for row in ctx.conn.execute(
            "SELECT order_id FROM dtc.orders WHERE sim_date = ?", [ctx.sim_date]
        ).fetchall()
    }
    rejected_ids = {
        row[0] for row in ctx.conn.execute(
            "SELECT event_id FROM workflow.events "
            "WHERE workflow = ? AND event_type = 'checkout_rejected' "
            "AND sim_date = ?", [WORKFLOW, ctx.sim_date]
        ).fetchall()
    }
    catalog_state = {sku: info.is_active for sku, info in ctx.skus.items()}
    try:
        for command in command_list:
            event_id = f"EVT-O2C-CHECKOUT-{command.command_id}"
            if command.sim_date != ctx.sim_date:
                results.append(
                    _result(
                        "dtc_order",
                        command.order_id,
                        accepted=False,
                        reason=ReasonCode.INVALID_AMOUNT,
                    )
                )
                continue
            if command.order_id in existing_ids or event_id in rejected_ids:
                replay = _dtc_replay(ctx.conn, command)
                if replay is None:
                    raise StructuralViolation(
                        f"preloaded DTC replay vanished for {command.order_id}"
                    )
                results.append(replay)
                continue
            causation_id = command.causation_id or command.command_id
            correlation_id = command.correlation_id or command.order_id
            fp = fingerprint(command)
            reason = _validate_lines(ctx.conn, command.lines, catalog_state)
            if reason is None and command.customer_id not in ctx.customers.by_id:
                reason = ReasonCode.UNKNOWN_CUSTOMER
            gross = _money(sum(line.unit_price * line.qty for line in command.lines))
            discount = _money(sum(line.discount_amount for line in command.lines))
            subtotal = _money(gross - discount)
            total = _money(subtotal + command.shipping_revenue + command.tax)
            if (
                reason is None
                and (
                    command.shipping_revenue < 0
                    or command.tax < 0
                    or command.processing_fee < 0
                    or command.processing_fee > total
                    or total <= 0
                    or _money(sum(line.tax_amount for line in command.lines))
                    != _money(command.tax)
                )
            ):
                reason = ReasonCode.INVALID_AMOUNT
            requested_by_sku: dict[str, int] = {}
            for line in command.lines:
                requested_by_sku[line.sku] = requested_by_sku.get(line.sku, 0) + line.qty
            short_sku = next(
                (
                    sku
                    for sku, qty in sorted(requested_by_sku.items())
                    if qty > ctx.available(sku) - reserved_delta.get(sku, 0)
                ),
                None,
            )
            if reason is None and short_sku is not None:
                reason = ReasonCode.INSUFFICIENT_INVENTORY
            if reason is not None:
                requested_qty = requested_by_sku.get(short_sku or "", 0)
                available_qty = max(
                    0,
                    ctx.available(short_sku or "")
                    - reserved_delta.get(short_sku or "", 0),
                )
                _record_exception(
                    ctx.conn,
                    event_id=event_id,
                    sim_date=command.sim_date,
                    event_type="checkout_rejected",
                    actor_id=command.actor_id,
                    causation_type=command.causation_type,
                    causation_id=causation_id,
                    correlation_id=correlation_id,
                    document_type="dtc_order",
                    document_id=command.order_id,
                    reason=reason,
                    detail={
                        "fingerprint": fp,
                        "channel": command.channel,
                        "sku": short_sku,
                        "requested_qty": requested_qty,
                        "available_qty": available_qty,
                        "order_id": command.order_id,
                    },
                )
                results.append(
                    _result(
                        "dtc_order",
                        command.order_id,
                        accepted=False,
                        reason=reason,
                        shortfall_qty=max(0, requested_qty - available_qty),
                    )
                )
                continue

            receipt_id = f"CR-DTC-{command.command_id}"
            order_rows.append(
                (
                    command.order_id,
                    command.sim_date,
                    command.customer_id,
                    command.channel,
                    subtotal,
                    discount,
                    _money(command.shipping_revenue),
                    _money(command.tax),
                    total,
                    command.promo_code,
                    "pending",
                    None,
                    None,
                    receipt_id,
                    fp,
                )
            )
            tax_remaining = _money(command.tax)
            for index, line in enumerate(command.lines):
                line_id = f"{command.order_id}-{index:02d}"
                line_tax = _money(line.tax_amount)
                if index == len(command.lines) - 1:
                    line_tax = tax_remaining
                tax_remaining = _money(tax_remaining - line_tax)
                unit_cost = (
                    line.unit_cost
                    if line.unit_cost is not None
                    else ctx.cost_of(line.sku)
                )
                item_rows.append(
                    (
                        line_id,
                        command.order_id,
                        command.sim_date,
                        line.sku,
                        line.qty,
                        _money(line.unit_price),
                        _money(line.discount_amount),
                        _money(line.unit_price * line.qty - line.discount_amount),
                        _money(unit_cost),
                        line_tax,
                    )
                )
                allocation_rows.append(
                    (
                        f"ALLOC-DTC-{line_id}",
                        command.sim_date,
                        "dtc",
                        command.order_id,
                        line_id,
                        line.sku,
                        "MAIN",
                        line.qty,
                        "reserved",
                        command.sim_date,
                        None,
                        None,
                        None,
                        200,
                        command.causation_type,
                        causation_id,
                        correlation_id,
                    )
                )
                reserved_delta[line.sku] = (
                    reserved_delta.get(line.sku, 0) + line.qty
                )
            receipt_rows.append(
                (
                    receipt_id,
                    command.sim_date,
                    command.sim_date,
                    "dtc_capture",
                    command.customer_id,
                    command.order_id,
                    None,
                    total,
                    _money(command.processing_fee),
                    "posted",
                    None,
                    None,
                    command.causation_type,
                    causation_id,
                    correlation_id,
                )
            )
            new_commands.append(command)
            results.append(
                _result(
                    "dtc_order",
                    command.order_id,
                    accepted=True,
                    reason=ReasonCode.APPLIED,
                    changed=True,
                    to_status="pending",
                    allocated_qty=sum(line.qty for line in command.lines),
                )
            )

        if new_commands:
            insert_rows(
                ctx.conn,
                "dtc.orders",
                [
                    "order_id", "sim_date", "customer_id", "channel", "subtotal",
                    "discount_amount", "shipping_revenue", "tax", "total",
                    "promo_code", "status", "ship_date", "cancel_date",
                    "capture_receipt_id", "acceptance_fingerprint",
                ],
                order_rows,
            )
            insert_rows(
                ctx.conn,
                "dtc.order_items",
                [
                    "order_item_id", "order_id", "sim_date", "sku", "qty",
                    "unit_price", "discount_amount", "line_total", "unit_cost",
                    "tax_amount",
                ],
                item_rows,
            )
            insert_rows(
                ctx.conn,
                "ops.order_allocations",
                [
                    "allocation_id", "sim_date", "channel", "order_id",
                    "order_line_id", "sku", "location_id", "qty", "status",
                    "reserved_date", "consumed_date", "released_date", "shipment_id",
                    "priority_rank", "causation_type", "causation_id", "correlation_id",
                ],
                allocation_rows,
            )
            charged = _money(
                sum(
                    sum(
                        line.unit_price * line.qty - line.discount_amount
                        for line in c.lines
                    )
                    + c.shipping_revenue
                    + c.tax
                    for c in new_commands
                )
            )
            fee = _money(sum(c.processing_fee for c in new_commands))
            tax = _money(sum(c.tax for c in new_commands))
            advance = _money(charged - tax)
            links: list[O2CJournalLink] = []
            for command in new_commands:
                subtotal = _money(
                    sum(
                        line.unit_price * line.qty - line.discount_amount
                        for line in command.lines
                    )
                )
                order_total = _money(
                    subtotal + command.shipping_revenue + command.tax
                )
                receipt_id = f"CR-DTC-{command.command_id}"
                links.append(
                    O2CJournalLink(
                        link_id=f"O2CL-CAPTURE-{receipt_id}",
                        sim_date=command.sim_date,
                        transition_type="dtc_payment_captured",
                        document_type="customer_receipt",
                        document_id=receipt_id,
                        cash_delta=_money(order_total - command.processing_fee),
                        customer_advance_delta=-_money(order_total - command.tax),
                        tax_payable_delta=-_money(command.tax),
                        fee_delta=_money(command.processing_fee),
                        causation_type=command.causation_type,
                        causation_id=command.causation_id or command.command_id,
                        correlation_id=command.correlation_id or command.order_id,
                    )
                )
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_dtc_checkout_batch",
                lines=[
                    ("1000", _money(charged - fee)),
                    ("6500", fee),
                    ("2150", -advance),
                    ("2200", -tax),
                ],
                memo=f"DTC checkout capture ({len(new_commands)} orders)",
                batch_id=f"DTC-CHECKOUT-{new_commands[0].sim_date:%Y%m%d}",
                cash_bucket="cash_in_dtc",
                links=links,
            )
            insert_rows(
                ctx.conn,
                "finance.customer_receipts",
                [
                    "receipt_id", "sim_date", "receipt_date", "receipt_type",
                    "customer_id", "order_id", "invoice_id", "amount",
                    "processing_fee", "status", "reverses_receipt_id", "journal_id",
                    "causation_type", "causation_id", "correlation_id",
                ],
                [
                    (*row[:11], journal_id, *row[12:])
                    for row in receipt_rows
                ],
            )
    except Exception:
        _restore_ledger(ctx, checkpoint)
        raise

    for sku, qty in reserved_delta.items():
        ctx.allocated[sku] = ctx.allocated.get(sku, 0) + qty
    return results


def _wholesale_replay(
    conn: duckdb.DuckDBPyConnection, command: WholesaleOrder
) -> CommandResult | None:
    row = conn.execute(
        "SELECT account_id, sku, qty_ordered, unit_price, order_date, "
        "requested_ship_date, status, acceptance_fingerprint "
        "FROM wholesale.wholesale_orders "
        "WHERE wholesale_order_id = ?",
        [command.order_id],
    ).fetchone()
    if row is None:
        prior_reason = _rejected_event_reason(
            conn,
            f"EVT-O2C-CHECKOUT-{command.command_id}",
            fingerprint(command),
        )
        if prior_reason is None:
            return None
        return _result(
            "wholesale_order",
            command.order_id,
            accepted=False,
            reason=prior_reason,
        )
    if row[7] != fingerprint(command):
        raise ValueError(
            f"wholesale order command/document collision with different payload: "
            f"{command.command_id}/{command.order_id}"
        )
    items = conn.execute(
        "SELECT sku, qty, unit_price FROM wholesale.wholesale_order_items "
        "WHERE wholesale_order_id = ? ORDER BY sku",
        [command.order_id],
    ).fetchall()
    expected_items = sorted(
        (line.sku, line.qty, _money(line.unit_price)) for line in command.lines
    )
    normalized_items = [
        (sku, int(qty), _money(unit_price)) for sku, qty, unit_price in items
    ]
    first = command.lines[0] if command.lines else None
    expected_header = (
        command.account_id,
        first.sku if first else None,
        sum(line.qty for line in command.lines),
        _money(first.unit_price if first else 0),
        command.sim_date,
        command.requested_ship_date,
    )
    actual_header = (
        row[0],
        row[1],
        int(row[2]),
        _money(row[3]),
        row[4],
        row[5],
    )
    if actual_header != expected_header or normalized_items != expected_items:
        raise ValueError(
            f"wholesale order command/document collision with different payload: "
            f"{command.command_id}/{command.order_id}"
        )
    expected_cause = (
        command.causation_type,
        command.causation_id or command.command_id,
        command.correlation_id or command.order_id,
    )
    allocation_rows = conn.execute(
        "SELECT order_line_id, coalesce(sum(qty), 0), min(causation_type), "
        "min(causation_id), min(correlation_id), count(DISTINCT causation_type), "
        "count(DISTINCT causation_id), count(DISTINCT correlation_id) "
        "FROM ops.order_allocations "
        "WHERE channel = 'wholesale' AND order_id = ? "
        "AND causation_type = ? AND causation_id = ? AND correlation_id = ? "
        "GROUP BY order_line_id",
        [command.order_id, *expected_cause],
    ).fetchall()
    allocations = {row[0]: row[1:] for row in allocation_rows}
    allocated = sum(int(row[0] or 0) for row in allocations.values())
    ordered = sum(line.qty for line in command.lines)
    for index, line in enumerate(command.lines):
        line_id = f"{command.order_id}-{index:02d}"
        persisted = allocations.get(line_id)
        line_allocated = int(persisted[0] or 0) if persisted else 0
        if persisted is not None and (
            tuple(persisted[1:4]) != expected_cause
            or any(int(value) != 1 for value in persisted[4:7])
        ):
            raise ValueError(
                f"wholesale order command/document collision with different payload: "
                f"{command.command_id}/{command.order_id}"
            )
        if line_allocated < line.qty:
            prior = _rejected_event_reason(
                conn,
                f"EVT-O2C-ALLOC-SHORT-{command.command_id}-{index:02d}",
                fingerprint(command),
            )
            if prior is None:
                raise StructuralViolation(
                    f"wholesale allocation shortfall lacks event for {line_id}"
                )
    return _result(
        "wholesale_order",
        command.order_id,
        accepted=True,
        reason=ReasonCode.IDEMPOTENT_REPLAY,
        from_status=row[6],
        to_status=row[6],
        allocated_qty=allocated,
        shortfall_qty=max(0, ordered - allocated),
    )


def accept_wholesale_orders(
    ctx: DayContext, commands: Iterable[WholesaleOrder]
) -> list[CommandResult]:
    """Book retailer demand and reserve available inventory in wholesale priority."""
    command_list = list(commands)
    if not command_list:
        return []
    results: list[CommandResult] = []
    reserved_delta: dict[str, int] = {}
    for command in command_list:
        if command.sim_date != ctx.sim_date:
            results.append(
                _result(
                    "wholesale_order",
                    command.order_id,
                    accepted=False,
                    reason=ReasonCode.INVALID_AMOUNT,
                )
            )
            continue
        replay = _wholesale_replay(ctx.conn, command)
        if replay is not None:
            results.append(replay)
            continue
        causation_id = command.causation_id or command.command_id
        correlation_id = command.correlation_id or command.order_id
        event_id = f"EVT-O2C-CHECKOUT-{command.command_id}"
        fp = fingerprint(command)
        reason = _validate_lines(ctx.conn, command.lines)
        if (
            reason is None
            and ctx.conn.execute(
                "SELECT 1 FROM wholesale.retail_accounts "
                "WHERE account_id = ? AND coalesce(status, 'active') = 'active'",
                [command.account_id],
            ).fetchone()
            is None
        ):
            reason = ReasonCode.UNKNOWN_ACCOUNT
        if command.requested_ship_date < command.sim_date:
            reason = ReasonCode.INVALID_AMOUNT
        if reason is not None:
            first_line = command.lines[0] if command.lines else None
            _record_exception(
                ctx.conn,
                event_id=event_id,
                sim_date=command.sim_date,
                event_type="checkout_rejected",
                actor_id=command.actor_id,
                causation_type=command.causation_type,
                causation_id=causation_id,
                correlation_id=correlation_id,
                document_type="wholesale_order",
                document_id=command.order_id,
                reason=reason,
                detail={
                    "fingerprint": fp,
                    "channel": "wholesale",
                    "sku": first_line.sku if first_line else None,
                    "requested_qty": sum(line.qty for line in command.lines),
                    "available_qty": (
                        ctx.available(first_line.sku) if first_line else 0
                    ),
                    "order_id": command.order_id,
                    "requested_ship_date": command.requested_ship_date,
                },
            )
            results.append(
                _result(
                    "wholesale_order",
                    command.order_id,
                    accepted=False,
                    reason=reason,
                )
            )
            continue
        first_line = command.lines[0]
        ctx.conn.execute(
            "INSERT INTO wholesale.wholesale_orders "
            "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
            " qty_shipped, unit_price, order_date, requested_ship_date, "
            " actual_ship_date, cancel_date, status, acceptance_fingerprint) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, NULL, NULL, 'pending', ?)",
            [
                command.order_id,
                command.sim_date,
                command.account_id,
                first_line.sku,
                sum(line.qty for line in command.lines),
                _money(first_line.unit_price),
                command.sim_date,
                command.requested_ship_date,
                fp,
            ],
        )
        item_rows = []
        allocation_rows = []
        allocated_total = shortfall_total = 0
        for index, line in enumerate(command.lines):
            line_id = f"{command.order_id}-{index:02d}"
            item_rows.append(
                (
                    line_id, command.order_id, command.sim_date, line.sku,
                    line.qty, _money(line.unit_price),
                )
            )
            available = max(
                0, ctx.available(line.sku) - reserved_delta.get(line.sku, 0)
            )
            allocated = min(line.qty, available)
            shortfall = line.qty - allocated
            allocated_total += allocated
            shortfall_total += shortfall
            if allocated > 0:
                allocation_rows.append(
                    (
                        f"ALLOC-WS-{line_id}", command.sim_date, "wholesale",
                        command.order_id, line_id, line.sku, "MAIN", allocated,
                        "reserved", command.sim_date, 100, command.causation_type,
                        causation_id, correlation_id,
                    )
                )
                reserved_delta[line.sku] = (
                    reserved_delta.get(line.sku, 0) + allocated
                )
            if shortfall > 0:
                _record_exception(
                    ctx.conn,
                    event_id=(
                        f"EVT-O2C-ALLOC-SHORT-{command.command_id}-{index:02d}"
                    ),
                    sim_date=command.sim_date,
                    event_type="allocation_shortfall",
                    actor_id=command.actor_id,
                    causation_type=command.causation_type,
                    causation_id=causation_id,
                    correlation_id=correlation_id,
                    document_type="wholesale_order",
                    document_id=command.order_id,
                    reason=ReasonCode.INSUFFICIENT_INVENTORY,
                    from_status="pending",
                    to_status="pending",
                    detail={
                        "fingerprint": fp,
                        "channel": "wholesale",
                        "sku": line.sku,
                        "requested_qty": line.qty,
                        "available_qty": available,
                        "allocated_qty": allocated,
                        "shortfall_qty": shortfall,
                        "order_id": command.order_id,
                        "requested_ship_date": command.requested_ship_date,
                    },
                )
        insert_rows(
            ctx.conn,
            "wholesale.wholesale_order_items",
            [
                "wholesale_order_item_id", "wholesale_order_id", "sim_date",
                "sku", "qty", "unit_price",
            ],
            item_rows,
        )
        if allocation_rows:
            insert_rows(
                ctx.conn,
                "ops.order_allocations",
                [
                    "allocation_id", "sim_date", "channel", "order_id",
                    "order_line_id", "sku", "location_id", "qty", "status",
                    "reserved_date", "priority_rank", "causation_type",
                    "causation_id", "correlation_id",
                ],
                allocation_rows,
            )
        results.append(
            _result(
                "wholesale_order",
                command.order_id,
                accepted=True,
                reason=ReasonCode.APPLIED,
                changed=True,
                to_status="pending",
                allocated_qty=allocated_total,
                shortfall_qty=shortfall_total,
            )
        )
    for sku, qty in reserved_delta.items():
        ctx.allocated[sku] = ctx.allocated.get(sku, 0) + qty
    return results
