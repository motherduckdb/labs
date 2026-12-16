"""Explicit DTC return request, receipt, and resolution lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from agentic_company.db.bulk import insert_rows, update_rows
from agentic_company.engine.context import DayContext
from agentic_company.erp.order_to_cash import (
    CommandResult,
    ReasonCode,
    StructuralViolation,
    _result,
)
from agentic_company.erp.order_to_cash_accounting import (
    O2CJournalLink,
    ledger_checkpoint,
    money,
    post_o2c_batch,
    restore_ledger,
)
from agentic_company.erp.order_to_cash_customer_effects import (
    CustomerEffect,
    apply_customer_effects,
)

RETURN_PROPENSITY_DELTA = -0.012


@dataclass(frozen=True)
class RequestReturn:
    command_id: str
    sim_date: date
    return_id: str
    order_id: str
    order_item_id: str
    shipment_id: str
    qty: int
    reason: str
    actor_id: str = "returns_policy"
    causation_type: str = "policy"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class ReceiveReturn:
    command_id: str
    sim_date: date
    return_id: str
    accepted_qty: int
    restock: bool
    actor_id: str = "returns_receiving"
    causation_type: str = "physical_event"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class ResolveReturn:
    command_id: str
    sim_date: date
    return_id: str
    resolution: str
    refund_amount: float = 0.0
    tax_amount: float = 0.0
    credit_id: str | None = None
    actor_id: str = "returns_policy"
    causation_type: str = "policy"
    causation_id: str | None = None
    correlation_id: str | None = None


def _cause(command: Any, fallback: str) -> tuple[str, str, str]:
    return (
        command.causation_type,
        command.causation_id or command.command_id,
        command.correlation_id or fallback,
    )


def _changed(
    document_id: str, from_status: str | None, to_status: str
) -> CommandResult:
    return _result(
        "dtc_return",
        document_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status=from_status,
        to_status=to_status,
    )


def _replay(document_id: str, status: str) -> CommandResult:
    return _result(
        "dtc_return",
        document_id,
        accepted=True,
        reason=ReasonCode.IDEMPOTENT_REPLAY,
        changed=False,
        from_status=status,
        to_status=status,
    )


def _require_unique(commands: Iterable[Any]) -> None:
    ids = [command.return_id for command in commands]
    if len(ids) != len(set(ids)):
        raise StructuralViolation("duplicate return_id in one O2C resolution batch")


def _require_active_day(ctx: DayContext, commands: Iterable[Any]) -> None:
    if any(command.sim_date != ctx.sim_date for command in commands):
        raise StructuralViolation("O2C return command date must equal the active day")


def request_returns(
    ctx: DayContext, commands: Iterable[RequestReturn]
) -> list[CommandResult]:
    """Create requests without collapsing receipt or refund."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    _require_unique(batch)
    if not batch:
        return []
    prepared: list[tuple[RequestReturn, tuple[Any, ...]]] = []
    results: list[CommandResult] = []
    claimed_by_line: dict[str, int] = {}
    return_ids = [command.return_id for command in batch]
    existing_by_id = {
        row[0]: row[1:]
        for row in ctx.conn.execute(
            "SELECT return_id, order_id, order_item_id, shipment_id, qty, reason, "
            "status FROM dtc.returns "
            "WHERE return_id IN (SELECT unnest(?::VARCHAR[]))",
            [return_ids],
        ).fetchall()
    }
    line_ids = list(dict.fromkeys(command.order_item_id for command in batch))
    source_by_key = {
        (row[0], row[1], row[2]): row[3:]
        for row in ctx.conn.execute(
            "SELECT i.order_item_id, i.order_id, s.shipment_id, i.sku, "
            "o.customer_id, s.qty "
            "FROM dtc.order_items i "
            "JOIN dtc.orders o ON o.order_id = i.order_id "
            "JOIN ops.outbound_shipments s ON s.order_line_id = i.order_item_id "
            "AND s.order_id = i.order_id "
            "WHERE i.order_item_id IN (SELECT unnest(?::VARCHAR[])) "
            "AND s.channel = 'dtc' AND s.status = 'delivered' "
            "AND s.delivered_date IS NOT NULL",
            [line_ids],
        ).fetchall()
    }
    claimed_by_line.update(
        {
            row[0]: int(row[1] or 0)
            for row in ctx.conn.execute(
                "SELECT order_item_id, coalesce(sum(qty), 0) FROM dtc.returns "
                "WHERE order_item_id IN (SELECT unnest(?::VARCHAR[])) "
                "AND status <> 'rejected' GROUP BY order_item_id",
                [line_ids],
            ).fetchall()
        }
    )
    for command in batch:
        if command.qty <= 0 or not command.reason.strip():
            raise StructuralViolation(f"invalid return request {command.return_id}")
        existing = existing_by_id.get(command.return_id)
        if existing is not None:
            expected = (
                command.order_id,
                command.order_item_id,
                command.shipment_id,
                command.qty,
                command.reason,
            )
            if existing[:5] != expected:
                raise ValueError(
                    f"return ID collision with different payload: {command.return_id}"
                )
            results.append(_replay(command.return_id, existing[5]))
            continue
        source = source_by_key.get(
            (command.order_item_id, command.order_id, command.shipment_id)
        )
        if source is None:
            raise StructuralViolation(
                f"return {command.return_id} lacks a delivered DTC order line"
            )
        claimed_by_line[command.order_item_id] = (
            claimed_by_line.get(command.order_item_id, 0) + command.qty
        )
        if claimed_by_line[command.order_item_id] > int(source[2]):
            raise StructuralViolation(
                f"return {command.return_id} exceeds shipped quantity"
            )
        prepared.append((command, source))

    rows = []
    for command, source in prepared:
        cause = _cause(command, command.order_id)
        rows.append(
            (
                command.return_id,
                command.sim_date,
                command.order_id,
                command.order_item_id,
                source[0],
                command.qty,
                command.reason,
                0,
                False,
                command.shipment_id,
                command.sim_date,
                "requested",
                0,
                *cause,
            )
        )
        results.append(_changed(command.return_id, None, "requested"))
    insert_rows(
        ctx.conn,
        "dtc.returns",
        [
            "return_id",
            "sim_date",
            "order_id",
            "order_item_id",
            "sku",
            "qty",
            "reason",
            "refund_amount",
            "was_restocked",
            "shipment_id",
            "requested_date",
            "status",
            "accepted_qty",
            "causation_type",
            "causation_id",
            "correlation_id",
        ],
        rows,
    )
    return results


def receive_returns(
    ctx: DayContext, commands: Iterable[ReceiveReturn]
) -> list[CommandResult]:
    """Receive accepted units and restock sellable units exactly once."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    _require_unique(batch)
    if not batch:
        return []
    prepared: list[tuple[ReceiveReturn, tuple[Any, ...], float]] = []
    results: list[CommandResult] = []
    rows_by_id = {
        row[0]: row[1:]
        for row in ctx.conn.execute(
            "SELECT r.return_id, r.status, r.qty, r.accepted_qty, r.sku, "
            "r.order_id, i.unit_cost, r.was_restocked FROM dtc.returns r "
            "JOIN dtc.order_items i ON i.order_item_id = r.order_item_id "
            "WHERE r.return_id IN (SELECT unnest(?::VARCHAR[]))",
            [[command.return_id for command in batch]],
        ).fetchall()
    }
    for command in batch:
        row = rows_by_id.get(command.return_id)
        if row is None:
            raise StructuralViolation(f"unknown return {command.return_id}")
        if row[0] == "received":
            if (
                int(row[2] or 0) != command.accepted_qty
                or bool(row[6]) != command.restock
            ):
                raise ValueError(
                    f"return receipt replay changed payload: {command.return_id}"
                )
            results.append(_replay(command.return_id, "received"))
            continue
        if row[0] != "requested":
            raise StructuralViolation(
                f"return {command.return_id} cannot move {row[0]} -> received"
            )
        if command.accepted_qty <= 0 or command.accepted_qty > int(row[1]):
            raise StructuralViolation(
                f"return {command.return_id} has invalid accepted quantity"
            )
        prepared.append((command, row, money(float(row[5]) * command.accepted_qty)))

    checkpoint = ledger_checkpoint(ctx)
    inventory_before = (dict(ctx.on_hand), dict(ctx.unit_cost))
    links: list[O2CJournalLink] = []
    restock_total = 0.0
    try:
        updates = []
        for command, row, restock_value in prepared:
            cause = _cause(command, row[4])
            updates.append(
                (
                    "received",
                    command.sim_date,
                    command.accepted_qty,
                    command.restock,
                    *cause,
                    command.return_id,
                )
            )
            if command.restock:
                ctx.receive(row[3], command.accepted_qty, float(row[5]))
                restock_total += restock_value
                links.append(
                    O2CJournalLink(
                        link_id=f"O2CL-RETURN-RECEIVE-{command.return_id}",
                        sim_date=command.sim_date,
                        transition_type="return_received",
                        document_type="dtc_return",
                        document_id=command.return_id,
                        inventory_delta=restock_value,
                        cogs_delta=-restock_value,
                        causation_type=cause[0],
                        causation_id=cause[1],
                        correlation_id=cause[2],
                    )
                )
            results.append(_changed(command.return_id, "requested", "received"))
        update_rows(
            ctx.conn,
            "dtc.returns",
            [
                "status",
                "received_date",
                "accepted_qty",
                "was_restocked",
                "causation_type",
                "causation_id",
                "correlation_id",
            ],
            "return_id",
            updates,
        )
        if links:
            post_o2c_batch(
                ctx,
                journal_kind="o2c_return_receipt_batch",
                lines=[("1200", money(restock_total)), ("5000", -money(restock_total))],
                memo=f"sellable return receipts ({len(links)} returns)",
                batch_id=f"RETURN-RECEIVE-{batch[0].sim_date:%Y%m%d}",
                links=links,
            )
    except Exception:
        restore_ledger(ctx, checkpoint)
        ctx.on_hand.clear()
        ctx.on_hand.update(inventory_before[0])
        ctx.unit_cost.clear()
        ctx.unit_cost.update(inventory_before[1])
        raise
    return results


def resolve_returns(
    ctx: DayContext, commands: Iterable[ResolveReturn]
) -> list[CommandResult]:
    """Refund received returns or reject requested/received returns."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    _require_unique(batch)
    if not batch:
        return []
    prepared: list[tuple[ResolveReturn, tuple[Any, ...], str | None]] = []
    results: list[CommandResult] = []
    credit_ids: set[str] = set()
    rows_by_id = {
        row[0]: row[1:]
        for row in ctx.conn.execute(
            "SELECT r.return_id, r.status, r.accepted_qty, r.order_id, "
            "o.customer_id, i.qty, i.line_total, coalesce(i.tax_amount, 0), "
            "r.refund_amount, r.credit_id "
            "FROM dtc.returns r "
            "JOIN dtc.orders o ON o.order_id = r.order_id "
            "JOIN dtc.order_items i ON i.order_item_id = r.order_item_id "
            "WHERE r.return_id IN (SELECT unnest(?::VARCHAR[]))",
            [[command.return_id for command in batch]],
        ).fetchall()
    }
    expected_credit_ids = [
        command.credit_id or f"CC-RETURN-{command.return_id}"
        for command in batch
    ]
    existing_credits = {
        row[0]: row[1:]
        for row in ctx.conn.execute(
            "SELECT credit_id, source_type, source_id, amount, tax_amount "
            "FROM finance.customer_credits "
            "WHERE credit_id IN (SELECT unnest(?::VARCHAR[]))",
            [expected_credit_ids],
        ).fetchall()
    }
    for command in batch:
        if command.resolution not in {"refunded", "rejected"}:
            raise StructuralViolation(
                f"unknown return resolution {command.resolution!r}"
            )
        row = rows_by_id.get(command.return_id)
        if row is None:
            raise StructuralViolation(f"unknown return {command.return_id}")
        if row[0] == command.resolution:
            if command.resolution == "refunded":
                credit = existing_credits.get(row[8])
                expected_credit_id = (
                    command.credit_id or f"CC-RETURN-{command.return_id}"
                )
                if (
                    money(row[7]) != money(command.refund_amount)
                    or row[8] != expected_credit_id
                    or credit is None
                    or credit[:2] != ("return", command.return_id)
                    or money(credit[2]) != money(command.refund_amount)
                    or money(credit[3]) != money(command.tax_amount)
                ):
                    raise ValueError(
                        "return resolution replay changed linked credit: "
                        f"{command.return_id}"
                    )
            results.append(_replay(command.return_id, row[0]))
            continue
        legal = (
            command.resolution == "refunded" and row[0] == "received"
        ) or (
            command.resolution == "rejected" and row[0] in {"requested", "received"}
        )
        if not legal:
            raise StructuralViolation(
                f"return {command.return_id} cannot move "
                f"{row[0]} -> {command.resolution}"
            )
        credit_id = command.credit_id or f"CC-RETURN-{command.return_id}"
        if command.resolution == "refunded":
            accepted_qty = int(row[1] or 0)
            merchandise_max = money(
                float(row[5]) / max(1, int(row[4])) * accepted_qty
            )
            tax_max = money(
                float(row[6]) / max(1, int(row[4])) * accepted_qty
            )
            merchandise_refund = money(
                command.refund_amount - command.tax_amount
            )
            if (
                command.refund_amount <= 0
                or merchandise_refund < -0.005
                or merchandise_refund > merchandise_max + 0.005
                or command.tax_amount < 0
                or money(command.tax_amount) > tax_max + 0.005
            ):
                raise StructuralViolation(
                    f"return {command.return_id} refund exceeds accepted value"
                )
            if credit_id in credit_ids or credit_id in existing_credits:
                raise ValueError(f"customer credit ID collision: {credit_id}")
            credit_ids.add(credit_id)
        prepared.append((command, row, credit_id))

    checkpoint = ledger_checkpoint(ctx)
    customer_before: dict[str, tuple[float, bool]] = {}
    links: list[O2CJournalLink] = []
    refund_total = tax_total = 0.0
    try:
        return_updates = []
        credit_rows = []
        customer_effects = []
        for command, row, credit_id in prepared:
            cause = _cause(command, row[2])
            return_updates.append(
                (
                    command.resolution,
                    command.sim_date,
                    money(command.refund_amount)
                    if command.resolution == "refunded"
                    else 0,
                    credit_id if command.resolution == "refunded" else None,
                    *cause,
                    command.return_id,
                )
            )
            if command.resolution == "refunded":
                credit_rows.append(
                    (
                        credit_id,
                        command.sim_date,
                        command.sim_date,
                        "return",
                        command.return_id,
                        row[0],
                        "refunded",
                        row[3],
                        row[2],
                        "cash_refund",
                        money(command.refund_amount),
                        money(command.tax_amount),
                        "posted",
                        *cause,
                    )
                )
                refund_total += money(command.refund_amount)
                tax_total += money(command.tax_amount)
                links.append(
                    O2CJournalLink(
                        link_id=f"O2CL-CREDIT-{credit_id}",
                        sim_date=command.sim_date,
                        transition_type="return_refunded",
                        document_type="customer_credit",
                        document_id=credit_id,
                        cash_delta=-money(command.refund_amount),
                        tax_payable_delta=money(command.tax_amount),
                        returns_delta=money(
                            command.refund_amount - command.tax_amount
                        ),
                        causation_type=cause[0],
                        causation_id=cause[1],
                        correlation_id=cause[2],
                    )
                )
                customer = ctx.customers.by_id.get(row[3])
                if customer is not None and row[3] not in customer_before:
                    customer_before[row[3]] = (
                        customer.repeat_propensity,
                        customer.dirty,
                    )
                customer_effects.append(
                    CustomerEffect(
                        effect_id=f"CXE-RETURN-{command.return_id}",
                        sim_date=command.sim_date,
                        customer_id=row[3],
                        source_type="return",
                        source_id=command.return_id,
                        propensity_delta=RETURN_PROPENSITY_DELTA,
                        causation_type=cause[0],
                        causation_id=cause[1],
                        correlation_id=cause[2],
                    )
                )
            results.append(_changed(command.return_id, row[0], command.resolution))
        update_rows(
            ctx.conn,
            "dtc.returns",
            [
                "status",
                "resolved_date",
                "refund_amount",
                "credit_id",
                "causation_type",
                "causation_id",
                "correlation_id",
            ],
            "return_id",
            return_updates,
        )
        insert_rows(
            ctx.conn,
            "finance.customer_credits",
            [
                "credit_id",
                "sim_date",
                "credit_date",
                "source_type",
                "source_id",
                "source_from_status",
                "source_to_status",
                "customer_id",
                "order_id",
                "credit_type",
                "amount",
                "tax_amount",
                "status",
                "causation_type",
                "causation_id",
                "correlation_id",
            ],
            credit_rows,
        )
        apply_customer_effects(ctx, customer_effects)
        if links:
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_return_refund_batch",
                lines=[
                    ("4300", money(refund_total - tax_total)),
                    ("2200", money(tax_total)),
                    ("1000", -money(refund_total)),
                ],
                memo=f"DTC return refunds ({len(links)} credits)",
                batch_id=f"RETURN-REFUND-{batch[0].sim_date:%Y%m%d}",
                links=links,
                cash_bucket="cash_in_dtc",
            )
            update_rows(
                ctx.conn,
                "finance.customer_credits",
                ["journal_id"],
                "credit_id",
                [(journal_id, link.document_id) for link in links],
            )
    except Exception:
        restore_ledger(ctx, checkpoint)
        for customer_id, (propensity, dirty) in customer_before.items():
            customer = ctx.customers.by_id[customer_id]
            customer.repeat_propensity = propensity
            customer.dirty = dirty
        ctx.customers._invalidate()
        raise
    return results


__all__ = [
    "ReceiveReturn",
    "RequestReturn",
    "ResolveReturn",
    "receive_returns",
    "request_returns",
    "resolve_returns",
]
