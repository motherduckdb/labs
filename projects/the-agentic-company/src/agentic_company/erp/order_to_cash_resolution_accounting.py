"""Customer cash and credit documents for O2C resolution."""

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
    flush_journal_links,
    ledger_checkpoint,
    money,
    post_o2c_batch,
    restore_ledger,
)


@dataclass(frozen=True)
class WholesaleCollection:
    command_id: str
    sim_date: date
    invoice_id: str
    amount: float
    receipt_id: str | None = None
    actor_id: str = "collections_policy"
    causation_type: str = "schedule"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class SupportRefund:
    command_id: str
    sim_date: date
    ticket_id: str
    amount: float
    credit_id: str | None = None
    actor_id: str = "support_policy"
    causation_type: str = "policy"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class ReverseCustomerReceipt:
    command_id: str
    sim_date: date
    receipt_id: str
    reversal_id: str | None = None
    actor_id: str = "finance"
    causation_type: str = "command"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class ReverseCustomerCredit:
    command_id: str
    sim_date: date
    credit_id: str
    reversal_id: str | None = None
    actor_id: str = "finance"
    causation_type: str = "command"
    causation_id: str | None = None
    correlation_id: str | None = None


_DELTA_FIELDS = (
    "cash_delta",
    "ar_delta",
    "inventory_delta",
    "customer_advance_delta",
    "tax_payable_delta",
    "dtc_revenue_delta",
    "wholesale_revenue_delta",
    "shipping_revenue_delta",
    "discount_delta",
    "returns_delta",
    "cogs_delta",
    "fee_delta",
    "chargeback_delta",
    "freight_delta",
)
_DELTA_ACCOUNTS = (
    "1000",
    "1100",
    "1200",
    "2150",
    "2200",
    "4000",
    "4100",
    "4150",
    "4200",
    "4300",
    "5000",
    "6500",
    "6400",
    "6300",
)


def _cause(command: Any, fallback: str) -> tuple[str, str, str]:
    return (
        command.causation_type,
        command.causation_id or command.command_id,
        command.correlation_id or fallback,
    )


def _result_changed(
    document_type: str, document_id: str, from_status: str | None, to_status: str
) -> CommandResult:
    return _result(
        document_type,
        document_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status=from_status,
        to_status=to_status,
    )


def _result_replay(
    document_type: str, document_id: str, status: str | None
) -> CommandResult:
    return _result(
        document_type,
        document_id,
        accepted=True,
        reason=ReasonCode.IDEMPOTENT_REPLAY,
        changed=False,
        from_status=status,
        to_status=status,
    )


def _invoice_status(amount: float, paid: float, credited: float) -> str:
    settled = paid + credited
    if settled <= 0.005:
        return "open"
    return "paid" if settled >= amount - 0.005 else "partially_paid"


def _require_active_day(ctx: DayContext, commands: Iterable[Any]) -> None:
    if any(command.sim_date != ctx.sim_date for command in commands):
        raise StructuralViolation(
            "O2C receipt or credit command date must equal the active day"
        )


def collect_wholesale_receivables(
    ctx: DayContext, commands: Iterable[WholesaleCollection]
) -> list[CommandResult]:
    """Post immutable wholesale receipts and derive invoice state from them."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    receipt_ids = [
        command.receipt_id
        or f"CR-WS-{command.invoice_id}-{command.sim_date:%Y%m%d}"
        for command in batch
    ]
    if len(receipt_ids) != len(set(receipt_ids)):
        raise StructuralViolation("duplicate customer receipt in collection batch")
    prepared: list[tuple[WholesaleCollection, tuple[Any, ...], str]] = []
    results: list[CommandResult] = []
    for command, receipt_id in zip(batch, receipt_ids, strict=True):
        if command.amount <= 0:
            raise StructuralViolation(f"invalid collection amount for {command.invoice_id}")
        invoice = ctx.conn.execute(
            "SELECT account_id, amount, coalesce(amount_paid, 0), "
            "coalesce(amount_credited, 0), invoice_date, status "
            "FROM finance.ar_invoices WHERE invoice_id = ?",
            [command.invoice_id],
        ).fetchone()
        if invoice is None:
            raise StructuralViolation(f"unknown invoice {command.invoice_id}")
        cause = _cause(command, command.invoice_id)
        existing = ctx.conn.execute(
            "SELECT sim_date, receipt_date, receipt_type, account_id, invoice_id, "
            "amount, causation_type, causation_id, correlation_id, status "
            "FROM finance.customer_receipts WHERE receipt_id = ?",
            [receipt_id],
        ).fetchone()
        if existing is not None:
            actual = (*existing[:5], money(existing[5]), *existing[6:9])
            expected = (
                command.sim_date,
                command.sim_date,
                "wholesale_collection",
                invoice[0],
                command.invoice_id,
                money(command.amount),
                *cause,
            )
            if actual != expected:
                raise ValueError(f"customer receipt ID collision: {receipt_id}")
            results.append(_result_replay("customer_receipt", receipt_id, existing[9]))
            continue
        open_amount = money(
            float(invoice[1]) - float(invoice[2]) - float(invoice[3])
        )
        if invoice[5] not in {"open", "partially_paid"} or money(
            command.amount
        ) > open_amount + 0.005:
            raise StructuralViolation(
                f"collection exceeds open balance for {command.invoice_id}"
            )
        prepared.append((command, invoice, receipt_id))

    checkpoint = ledger_checkpoint(ctx)
    links: list[O2CJournalLink] = []
    collected = 0.0
    try:
        for command, invoice, receipt_id in prepared:
            causation_type, causation_id, correlation_id = _cause(
                command, command.invoice_id
            )
            ctx.conn.execute(
                "INSERT INTO finance.customer_receipts "
                "(receipt_id, sim_date, receipt_date, receipt_type, account_id, "
                "invoice_id, amount, status, causation_type, causation_id, "
                "correlation_id) VALUES (?, ?, ?, 'wholesale_collection', ?, ?, ?, "
                "'posted', ?, ?, ?)",
                [
                    receipt_id,
                    command.sim_date,
                    command.sim_date,
                    invoice[0],
                    command.invoice_id,
                    money(command.amount),
                    causation_type,
                    causation_id,
                    correlation_id,
                ],
            )
            paid = money(float(invoice[2]) + command.amount)
            status = _invoice_status(float(invoice[1]), paid, float(invoice[3]))
            ctx.conn.execute(
                "UPDATE finance.ar_invoices SET amount_paid = ?, paid_date = ?, "
                "days_outstanding = ?, status = ? WHERE invoice_id = ?",
                [
                    paid,
                    command.sim_date if status == "paid" else None,
                    (command.sim_date - invoice[4]).days,
                    status,
                    command.invoice_id,
                ],
            )
            collected += money(command.amount)
            links.append(
                O2CJournalLink(
                    link_id=f"O2CL-RECEIPT-{receipt_id}",
                    sim_date=command.sim_date,
                    transition_type="wholesale_collected",
                    document_type="customer_receipt",
                    document_id=receipt_id,
                    cash_delta=money(command.amount),
                    ar_delta=-money(command.amount),
                    causation_type=causation_type,
                    causation_id=causation_id,
                    correlation_id=correlation_id,
                )
            )
            results.append(
                _result_changed("customer_receipt", receipt_id, None, "posted")
            )
        if links:
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_wholesale_collection_batch",
                lines=[("1000", money(collected)), ("1100", -money(collected))],
                memo=f"wholesale collections ({len(links)} receipts)",
                batch_id=f"WS-COLLECTION-{batch[0].sim_date:%Y%m%d}",
                links=links,
                cash_bucket="cash_in_wholesale_ar",
            )
            ctx.conn.executemany(
                "UPDATE finance.customer_receipts SET journal_id = ? "
                "WHERE receipt_id = ?",
                [(journal_id, link.document_id) for link in links],
            )
            ctx.bump("ar_collected", money(collected))
    except Exception:
        restore_ledger(ctx, checkpoint)
        raise
    return results


def issue_support_refunds(
    ctx: DayContext, commands: Iterable[SupportRefund]
) -> list[CommandResult]:
    """Turn resolved support rulings into explicit cash-refund credits."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    if not batch:
        return []
    credit_ids = [
        command.credit_id or f"CC-SUPPORT-{command.ticket_id}" for command in batch
    ]
    if len(credit_ids) != len(set(credit_ids)):
        raise StructuralViolation("duplicate support refund credit in one batch")
    ticket_ids = list(dict.fromkeys(command.ticket_id for command in batch))
    tickets_by_id = {
        row[0]: row[1:]
        for row in ctx.conn.execute(
            "SELECT ticket_id, customer_id, order_id, status, refund_issued, "
            "refund_amount FROM cx.support_tickets "
            "WHERE ticket_id IN (SELECT unnest(?::VARCHAR[]))",
            [ticket_ids],
        ).fetchall()
    }
    credits_by_id = {
        row[0]: row[1:]
        for row in ctx.conn.execute(
            "SELECT credit_id, sim_date, credit_date, source_type, source_id, "
            "source_from_status, source_to_status, customer_id, order_id, "
            "credit_type, amount, tax_amount, causation_type, causation_id, "
            "correlation_id, status FROM finance.customer_credits "
            "WHERE credit_id IN (SELECT unnest(?::VARCHAR[]))",
            [credit_ids],
        ).fetchall()
    }
    prepared: list[tuple[int, SupportRefund, tuple[Any, ...], str]] = []
    results: list[CommandResult | None] = [None] * len(batch)
    for index, (command, credit_id) in enumerate(
        zip(batch, credit_ids, strict=True)
    ):
        ticket = tickets_by_id.get(command.ticket_id)
        if ticket is None:
            raise StructuralViolation(
                f"support ticket {command.ticket_id} does not authorize refund"
            )
        cause = _cause(command, command.ticket_id)
        existing = credits_by_id.get(credit_id)
        if existing is not None:
            actual = (*existing[:9], money(existing[9]), money(existing[10]), *existing[11:14])
            expected = (
                command.sim_date,
                command.sim_date,
                "support_ticket",
                command.ticket_id,
                ticket[2],
                "refund_approved",
                ticket[0],
                ticket[1],
                "cash_refund",
                money(command.amount),
                0.0,
                *cause,
            )
            if actual != expected:
                raise ValueError(f"customer credit ID collision: {credit_id}")
            results[index] = _result_replay(
                "customer_credit", credit_id, existing[14]
            )
            continue
        if (
            ticket[2] not in {"open", "resolved"}
            or not bool(ticket[3])
            or command.amount <= 0
            or money(ticket[4]) != money(command.amount)
        ):
            raise StructuralViolation(
                f"support ticket {command.ticket_id} does not authorize refund"
            )
        prepared.append((index, command, ticket, credit_id))

    checkpoint = ledger_checkpoint(ctx)
    links: list[O2CJournalLink] = []
    credit_rows: list[tuple[Any, ...]] = []
    total = 0.0
    try:
        for index, command, ticket, credit_id in prepared:
            causation_type, causation_id, correlation_id = _cause(
                command, command.ticket_id
            )
            credit_rows.append(
                (
                    credit_id,
                    command.sim_date,
                    command.sim_date,
                    "support_ticket",
                    command.ticket_id,
                    ticket[2],
                    "refund_approved",
                    ticket[0],
                    ticket[1],
                    "cash_refund",
                    money(command.amount),
                    0.0,
                    "posted",
                    causation_type,
                    causation_id,
                    correlation_id,
                )
            )
            total += money(command.amount)
            links.append(
                O2CJournalLink(
                    link_id=f"O2CL-CREDIT-{credit_id}",
                    sim_date=command.sim_date,
                    transition_type="support_refunded",
                    document_type="customer_credit",
                    document_id=credit_id,
                    cash_delta=-money(command.amount),
                    returns_delta=money(command.amount),
                    causation_type=causation_type,
                    causation_id=causation_id,
                    correlation_id=correlation_id,
                )
            )
            results[index] = (
                _result_changed("customer_credit", credit_id, None, "posted")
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
        if links:
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_support_refund_batch",
                lines=[("4300", money(total)), ("1000", -money(total))],
                memo=f"support goodwill refunds ({len(links)} credits)",
                batch_id=f"SUPPORT-REFUND-{batch[0].sim_date:%Y%m%d}",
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
        raise
    if any(result is None for result in results):
        raise RuntimeError("support refund batch did not produce one result per command")
    return [result for result in results if result is not None]


def _original_link(
    ctx: DayContext, document_type: str, document_id: str
) -> tuple[float, ...]:
    # Same-day reversals can follow a deferred original posting. Materialize
    # the batch before resolving its exact signed accounting contribution.
    flush_journal_links(ctx)
    row = ctx.conn.execute(
        f"SELECT {', '.join(_DELTA_FIELDS)} FROM finance.o2c_journal_links "
        "WHERE document_type = ? AND document_id = ?",
        [document_type, document_id],
    ).fetchone()
    if row is None:
        raise StructuralViolation(
            f"{document_type} {document_id} has no accounting link"
        )
    return tuple(float(value or 0) for value in row)


def _reversal(
    *,
    sim_date: date,
    reversal_id: str,
    document_type: str,
    transition_type: str,
    original_delta: tuple[float, ...],
    cause: tuple[str, str, str],
) -> tuple[O2CJournalLink, list[tuple[str, float]]]:
    values = tuple(money(-value) for value in original_delta)
    deltas = dict(zip(_DELTA_FIELDS, values, strict=True))
    link = O2CJournalLink(
        link_id=f"O2CL-REVERSAL-{reversal_id}",
        sim_date=sim_date,
        transition_type=transition_type,
        document_type=document_type,
        document_id=reversal_id,
        causation_type=cause[0],
        causation_id=cause[1],
        correlation_id=cause[2],
        **deltas,
    )
    return link, [
        (account, amount)
        for account, amount in zip(_DELTA_ACCOUNTS, values, strict=True)
        if abs(amount) > 0.005
    ]


def _summed_lines(lines: Iterable[tuple[str, float]]) -> list[tuple[str, float]]:
    totals: dict[str, float] = {}
    for account, amount in lines:
        totals[account] = money(totals.get(account, 0) + amount)
    return [(account, amount) for account, amount in totals.items() if amount]


def reverse_customer_receipts(
    ctx: DayContext, commands: Iterable[ReverseCustomerReceipt]
) -> list[CommandResult]:
    """Reverse wholesale receipts with one exact compensating document."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    if len({command.receipt_id for command in batch}) != len(batch):
        raise StructuralViolation("duplicate receipt reversal in one batch")
    prepared = []
    results: list[CommandResult] = []
    for command in batch:
        row = ctx.conn.execute(
            "SELECT receipt_type, account_id, invoice_id, amount, status "
            "FROM finance.customer_receipts WHERE receipt_id = ?",
            [command.receipt_id],
        ).fetchone()
        if row is None:
            raise StructuralViolation(f"unknown receipt {command.receipt_id}")
        reversal_id = command.reversal_id or f"CR-REV-{command.receipt_id}"
        cause = _cause(command, row[2])
        existing = ctx.conn.execute(
            "SELECT sim_date, receipt_date, receipt_type, account_id, invoice_id, "
            "amount, status, reverses_receipt_id, causation_type, causation_id, "
            "correlation_id "
            "FROM finance.customer_receipts WHERE receipt_id = ?",
            [reversal_id],
        ).fetchone()
        if existing is not None:
            actual = (*existing[:5], money(existing[5]), *existing[6:])
            expected = (
                command.sim_date,
                command.sim_date,
                "reversal",
                row[1],
                row[2],
                money(row[3]),
                "posted",
                command.receipt_id,
                *cause,
            )
            if actual != expected:
                raise ValueError(f"receipt reversal ID collision: {reversal_id}")
            results.append(
                _result_replay("customer_receipt", reversal_id, existing[6])
            )
            continue
        if row[0] != "wholesale_collection" or row[4] != "posted":
            raise StructuralViolation(f"receipt {command.receipt_id} cannot be reversed")
        if ctx.conn.execute(
            "SELECT 1 FROM finance.customer_receipts "
            "WHERE reverses_receipt_id = ?",
            [command.receipt_id],
        ).fetchone():
            raise StructuralViolation(
                f"receipt {command.receipt_id} already has a compensator"
            )
        prepared.append(
            (
                command,
                row,
                reversal_id,
                _original_link(ctx, "customer_receipt", command.receipt_id),
            )
        )

    checkpoint = ledger_checkpoint(ctx)
    links: list[O2CJournalLink] = []
    lines: list[tuple[str, float]] = []
    try:
        for command, row, reversal_id, original_delta in prepared:
            cause = _cause(command, row[2])
            ctx.conn.execute(
                "UPDATE finance.customer_receipts SET status = 'reversed' "
                "WHERE receipt_id = ? AND status = 'posted'",
                [command.receipt_id],
            )
            ctx.conn.execute(
                "INSERT INTO finance.customer_receipts "
                "(receipt_id, sim_date, receipt_date, receipt_type, account_id, "
                "invoice_id, amount, status, reverses_receipt_id, causation_type, "
                "causation_id, correlation_id) VALUES (?, ?, ?, 'reversal', ?, ?, ?, "
                "'posted', ?, ?, ?, ?)",
                [
                    reversal_id,
                    command.sim_date,
                    command.sim_date,
                    row[1],
                    row[2],
                    row[3],
                    command.receipt_id,
                    *cause,
                ],
            )
            invoice = ctx.conn.execute(
                "SELECT amount, coalesce(amount_paid, 0), "
                "coalesce(amount_credited, 0) FROM finance.ar_invoices "
                "WHERE invoice_id = ?",
                [row[2]],
            ).fetchone()
            paid = money(float(invoice[1]) - float(row[3]))
            status = _invoice_status(float(invoice[0]), paid, float(invoice[2]))
            ctx.conn.execute(
                "UPDATE finance.ar_invoices SET amount_paid = ?, paid_date = NULL, "
                "status = ? WHERE invoice_id = ?",
                [paid, status, row[2]],
            )
            link, entry_lines = _reversal(
                sim_date=command.sim_date,
                reversal_id=reversal_id,
                document_type="customer_receipt",
                transition_type="customer_receipt_reversed",
                original_delta=original_delta,
                cause=cause,
            )
            links.append(link)
            lines.extend(entry_lines)
            results.append(
                _result_changed("customer_receipt", reversal_id, None, "posted")
            )
        if links:
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_receipt_reversal_batch",
                lines=_summed_lines(lines),
                memo=f"customer receipt reversals ({len(links)} receipts)",
                batch_id=f"RECEIPT-REVERSAL-{batch[0].sim_date:%Y%m%d}",
                links=links,
                cash_bucket="cash_in_wholesale_ar",
            )
            ctx.conn.executemany(
                "UPDATE finance.customer_receipts SET journal_id = ? "
                "WHERE receipt_id = ?",
                [(journal_id, link.document_id) for link in links],
            )
    except Exception:
        restore_ledger(ctx, checkpoint)
        raise
    return results


def reverse_customer_credits(
    ctx: DayContext, commands: Iterable[ReverseCustomerCredit]
) -> list[CommandResult]:
    """Reverse a posted credit using the exact inverse accounting link."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    if len({command.credit_id for command in batch}) != len(batch):
        raise StructuralViolation("duplicate credit reversal in one batch")
    prepared = []
    results: list[CommandResult] = []
    for command in batch:
        row = ctx.conn.execute(
            "SELECT source_type, source_id, source_from_status, source_to_status, "
            "customer_id, account_id, order_id, invoice_id, credit_type, amount, "
            "tax_amount, status FROM finance.customer_credits WHERE credit_id = ?",
            [command.credit_id],
        ).fetchone()
        if row is None:
            raise StructuralViolation(f"unknown customer credit {command.credit_id}")
        if row[0] == "dtc_order":
            raise StructuralViolation(
                "DTC cancellation credit cannot be reversed without "
                "atomically reopening and re-reserving the order"
            )
        reversal_id = command.reversal_id or f"CC-REV-{command.credit_id}"
        cause = _cause(command, row[1])
        existing = ctx.conn.execute(
            "SELECT sim_date, credit_date, source_type, source_id, "
            "source_from_status, source_to_status, customer_id, account_id, "
            "order_id, invoice_id, credit_type, amount, tax_amount, status, "
            "reverses_credit_id, causation_type, causation_id, correlation_id "
            "FROM finance.customer_credits WHERE credit_id = ?",
            [reversal_id],
        ).fetchone()
        if existing is not None:
            actual = (
                *existing[:11],
                money(existing[11]),
                money(existing[12]),
                *existing[13:],
            )
            expected = (
                command.sim_date,
                command.sim_date,
                *row[:8],
                "reversal",
                money(row[9]),
                money(row[10]),
                "posted",
                command.credit_id,
                *cause,
            )
            if actual != expected:
                raise ValueError(f"credit reversal ID collision: {reversal_id}")
            results.append(_result_replay("customer_credit", reversal_id, existing[13]))
            continue
        if row[8] == "reversal" or row[11] != "posted":
            raise StructuralViolation(
                f"customer credit {command.credit_id} cannot be reversed"
            )
        if ctx.conn.execute(
            "SELECT 1 FROM finance.customer_credits WHERE reverses_credit_id = ?",
            [command.credit_id],
        ).fetchone():
            raise StructuralViolation(
                f"customer credit {command.credit_id} already has a compensator"
            )
        prepared.append(
            (
                command,
                row,
                reversal_id,
                _original_link(ctx, "customer_credit", command.credit_id),
            )
        )

    checkpoint = ledger_checkpoint(ctx)
    links: list[O2CJournalLink] = []
    lines: list[tuple[str, float]] = []
    try:
        for command, row, reversal_id, original_delta in prepared:
            cause = _cause(command, row[1])
            ctx.conn.execute(
                "UPDATE finance.customer_credits SET status = 'reversed' "
                "WHERE credit_id = ? AND status = 'posted'",
                [command.credit_id],
            )
            ctx.conn.execute(
                "INSERT INTO finance.customer_credits "
                "(credit_id, sim_date, credit_date, source_type, source_id, "
                "source_from_status, source_to_status, customer_id, account_id, "
                "order_id, invoice_id, credit_type, amount, tax_amount, status, "
                "reverses_credit_id, causation_type, causation_id, correlation_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reversal', ?, ?, "
                "'posted', ?, ?, ?, ?)",
                [
                    reversal_id,
                    command.sim_date,
                    command.sim_date,
                    *row[:8],
                    row[9],
                    row[10],
                    command.credit_id,
                    *cause,
                ],
            )
            if row[8] == "ar_credit":
                invoice = ctx.conn.execute(
                    "SELECT amount, coalesce(amount_paid, 0), "
                    "coalesce(amount_credited, 0) FROM finance.ar_invoices "
                    "WHERE invoice_id = ?",
                    [row[7]],
                ).fetchone()
                credited = money(float(invoice[2]) - float(row[9]))
                status = _invoice_status(
                    float(invoice[0]), float(invoice[1]), credited
                )
                ctx.conn.execute(
                    "UPDATE finance.ar_invoices SET amount_credited = ?, "
                    "paid_date = CASE WHEN ? = 'paid' THEN paid_date ELSE NULL END, "
                    "status = ? WHERE invoice_id = ?",
                    [credited, status, status, row[7]],
                )
            link, entry_lines = _reversal(
                sim_date=command.sim_date,
                reversal_id=reversal_id,
                document_type="customer_credit",
                transition_type="customer_credit_reversed",
                original_delta=original_delta,
                cause=cause,
            )
            links.append(link)
            lines.extend(entry_lines)
            results.append(
                _result_changed("customer_credit", reversal_id, None, "posted")
            )
        if links:
            posting_lines = _summed_lines(lines)
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_credit_reversal_batch",
                lines=posting_lines,
                memo=f"customer credit reversals ({len(links)} credits)",
                batch_id=f"CREDIT-REVERSAL-{batch[0].sim_date:%Y%m%d}",
                links=links,
                cash_bucket=(
                    "cash_in_dtc"
                    if any(account == "1000" for account, _ in posting_lines)
                    else None
                ),
            )
            ctx.conn.executemany(
                "UPDATE finance.customer_credits SET journal_id = ? "
                "WHERE credit_id = ?",
                [(journal_id, link.document_id) for link in links],
            )
    except Exception:
        restore_ledger(ctx, checkpoint)
        raise
    return results


__all__ = [
    "ReverseCustomerCredit",
    "ReverseCustomerReceipt",
    "SupportRefund",
    "WholesaleCollection",
    "collect_wholesale_receivables",
    "issue_support_refunds",
    "reverse_customer_credits",
    "reverse_customer_receipts",
]
