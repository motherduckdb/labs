"""Wholesale chargeback open, dispute, and resolution lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import ceil
from typing import Any, Iterable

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


@dataclass(frozen=True)
class OpenChargeback:
    command_id: str
    sim_date: date
    chargeback_id: str
    invoice_id: str
    order_id: str
    account_id: str
    reason: str
    amount: float
    actor_id: str = "retailer"
    causation_type: str = "counterparty"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class DisputeChargeback:
    command_id: str
    sim_date: date
    chargeback_id: str
    actor_id: str = "sales"
    causation_type: str = "command"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class ResolveChargeback:
    command_id: str
    sim_date: date
    chargeback_id: str
    resolution: str
    amount: float = 0.0
    actor_id: str = "retailer"
    causation_type: str = "counterparty"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class ShipmentChargebackAssessment:
    """Observable shipment performance used to assess a retailer deduction."""

    shipment_id: str
    invoice_id: str
    order_id: str
    account_id: str
    invoice_amount: float
    unit_price: float
    ordered_qty: int
    shipped_qty_after: int
    fill_rate_requirement: float
    account_chargeback_rate: float
    days_late: int
    causation_type: str = "shipment_performance"
    causation_id: str | None = None
    correlation_id: str | None = None


def _cause(command: Any, fallback: str) -> tuple[str, str, str]:
    return (
        command.causation_type,
        command.causation_id or command.command_id,
        command.correlation_id or fallback,
    )


def _changed(
    chargeback_id: str, from_status: str | None, to_status: str
) -> CommandResult:
    return _result(
        "chargeback",
        chargeback_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status=from_status,
        to_status=to_status,
    )


def _replay(chargeback_id: str, status: str) -> CommandResult:
    return _result(
        "chargeback",
        chargeback_id,
        accepted=True,
        reason=ReasonCode.IDEMPOTENT_REPLAY,
        changed=False,
        from_status=status,
        to_status=status,
    )


def _require_unique(commands: Iterable[Any]) -> None:
    ids = [command.chargeback_id for command in commands]
    if len(ids) != len(set(ids)):
        raise StructuralViolation(
            "duplicate chargeback_id in one O2C resolution batch"
        )


def _require_active_day(ctx: DayContext, commands: Iterable[Any]) -> None:
    if any(command.sim_date != ctx.sim_date for command in commands):
        raise StructuralViolation(
            "O2C chargeback command date must equal the active day"
        )


def _invoice_status(amount: float, paid: float, credited: float) -> str:
    settled = paid + credited
    if settled <= 0.005:
        return "open"
    return "paid" if settled >= amount - 0.005 else "partially_paid"


def _shipment_claim(
    ctx: DayContext, assessment: ShipmentChargebackAssessment
) -> tuple[str, float] | None:
    """Return one invoice-bounded claim covering all shipment service failures."""
    if (
        assessment.invoice_amount <= 0
        or assessment.ordered_qty <= 0
        or assessment.shipped_qty_after <= 0
    ):
        raise StructuralViolation(
            f"invalid shipment chargeback assessment {assessment.shipment_id}"
        )
    reasons: list[str] = []
    amount = 0.0
    fill_requirement = max(0.0, min(1.0, assessment.fill_rate_requirement))
    fill_rate = assessment.shipped_qty_after / assessment.ordered_qty
    if fill_rate + 0.000_001 < fill_requirement:
        required_qty = ceil(assessment.ordered_qty * fill_requirement)
        shortfall_qty = max(0, required_qty - assessment.shipped_qty_after)
        shortfall_penalty = (
            shortfall_qty
            * assessment.unit_price
            * max(0.0, ctx.params.wholesale.chargeback_pct_of_shortfall)
        )
        account_penalty = (
            assessment.invoice_amount
            * max(0.0, assessment.account_chargeback_rate)
        )
        amount += max(shortfall_penalty, account_penalty)
        reasons.append(
            f"fill_rate_{fill_rate:.4f}_below_{fill_requirement:.4f}"
        )
    if assessment.days_late > int(ctx.params.wholesale.on_time_window_days):
        amount += (
            assessment.invoice_amount
            * max(0.0, ctx.params.wholesale.late_ship_chargeback_pct)
        )
        reasons.append("late_shipment")
    claim_amount = money(min(assessment.invoice_amount, amount))
    if not reasons or claim_amount <= 0.005:
        return None
    return "+".join(reasons), claim_amount


def settle_shipment_chargebacks(
    ctx: DayContext, assessments: Iterable[ShipmentChargebackAssessment]
) -> list[CommandResult]:
    """Open and accept retailer claims caused by shipment service failures.

    Combining every failure on a shipment into one claim prevents concurrent
    deductions from crediting more than the affected invoice.
    """
    opens: list[OpenChargeback] = []
    resolutions: list[ResolveChargeback] = []
    for assessment in assessments:
        claim = _shipment_claim(ctx, assessment)
        if claim is None:
            continue
        reason, amount = claim
        chargeback_id = f"CB-{assessment.shipment_id}"
        cause_id = assessment.causation_id or assessment.shipment_id
        correlation_id = assessment.correlation_id or assessment.order_id
        opens.append(
            OpenChargeback(
                command_id=f"OPEN-{chargeback_id}",
                sim_date=ctx.sim_date,
                chargeback_id=chargeback_id,
                invoice_id=assessment.invoice_id,
                order_id=assessment.order_id,
                account_id=assessment.account_id,
                reason=reason,
                amount=amount,
                causation_type=assessment.causation_type,
                causation_id=cause_id,
                correlation_id=correlation_id,
            )
        )
        resolutions.append(
            ResolveChargeback(
                command_id=f"ACCEPT-{chargeback_id}",
                sim_date=ctx.sim_date,
                chargeback_id=chargeback_id,
                resolution="accepted",
                amount=amount,
                causation_type=assessment.causation_type,
                causation_id=cause_id,
                correlation_id=correlation_id,
            )
        )
    if not opens:
        return []
    open_chargebacks(ctx, opens)
    results = resolve_chargebacks(ctx, resolutions)
    ctx.bump(
        "chargebacks",
        sum(
            resolution.amount
            for resolution, result in zip(resolutions, results, strict=True)
            if result.changed
        ),
    )
    return results


def open_chargebacks(
    ctx: DayContext, commands: Iterable[OpenChargeback]
) -> list[CommandResult]:
    """Open deductions only against an existing order invoice."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    _require_unique(batch)
    prepared: list[OpenChargeback] = []
    results: list[CommandResult] = []
    for command in batch:
        if command.amount <= 0 or not command.reason.strip():
            raise StructuralViolation(f"invalid chargeback {command.chargeback_id}")
        existing = ctx.conn.execute(
            "SELECT invoice_id, wholesale_order_id, account_id, reason, amount, status "
            "FROM wholesale.chargebacks WHERE chargeback_id = ?",
            [command.chargeback_id],
        ).fetchone()
        if existing is not None:
            expected = (
                command.invoice_id,
                command.order_id,
                command.account_id,
                command.reason,
                money(command.amount),
            )
            actual = (*existing[:4], money(existing[4]))
            if actual != expected:
                raise ValueError(
                    f"chargeback ID collision: {command.chargeback_id}"
                )
            results.append(_replay(command.chargeback_id, existing[5]))
            continue
        invoice = ctx.conn.execute(
            "SELECT wholesale_order_id, account_id, amount "
            "FROM finance.ar_invoices "
            "WHERE invoice_id = ?",
            [command.invoice_id],
        ).fetchone()
        if (
            invoice is None
            or invoice[0] != command.order_id
            or invoice[1] != command.account_id
        ):
            raise StructuralViolation(
                f"chargeback {command.chargeback_id} has invalid invoice/order/account"
            )
        if money(command.amount) > money(invoice[2]) + 0.005:
            raise StructuralViolation(
                f"chargeback {command.chargeback_id} exceeds invoice amount"
            )
        prepared.append(command)

    for command in prepared:
        cause = _cause(command, command.order_id)
        ctx.conn.execute(
            "INSERT INTO wholesale.chargebacks "
            "(chargeback_id, sim_date, account_id, wholesale_order_id, reason, "
            "amount, was_disputed, invoice_id, status, opened_date, "
            "causation_type, causation_id, correlation_id) "
            "VALUES (?, ?, ?, ?, ?, ?, false, ?, 'open', ?, ?, ?, ?)",
            [
                command.chargeback_id,
                command.sim_date,
                command.account_id,
                command.order_id,
                command.reason,
                money(command.amount),
                command.invoice_id,
                command.sim_date,
                *cause,
            ],
        )
        results.append(_changed(command.chargeback_id, None, "open"))
    return results


def dispute_chargebacks(
    ctx: DayContext, commands: Iterable[DisputeChargeback]
) -> list[CommandResult]:
    batch = list(commands)
    _require_active_day(ctx, batch)
    _require_unique(batch)
    prepared: list[tuple[DisputeChargeback, str]] = []
    results: list[CommandResult] = []
    for command in batch:
        row = ctx.conn.execute(
            "SELECT status, wholesale_order_id FROM wholesale.chargebacks "
            "WHERE chargeback_id = ?",
            [command.chargeback_id],
        ).fetchone()
        if row is None:
            raise StructuralViolation(f"unknown chargeback {command.chargeback_id}")
        if row[0] == "disputed":
            results.append(_replay(command.chargeback_id, "disputed"))
            continue
        if row[0] != "open":
            raise StructuralViolation(
                f"chargeback {command.chargeback_id} cannot move "
                f"{row[0]} -> disputed"
            )
        prepared.append((command, row[1]))
    for command, order_id in prepared:
        cause = _cause(command, order_id)
        ctx.conn.execute(
            "UPDATE wholesale.chargebacks SET status = 'disputed', "
            "was_disputed = true, disputed_date = ?, causation_type = ?, "
            "causation_id = ?, correlation_id = ? WHERE chargeback_id = ?",
            [command.sim_date, *cause, command.chargeback_id],
        )
        results.append(_changed(command.chargeback_id, "open", "disputed"))
    return results


def resolve_chargebacks(
    ctx: DayContext, commands: Iterable[ResolveChargeback]
) -> list[CommandResult]:
    """Resolve deductions; accepted/upheld amounts become AR/cash credits."""
    batch = list(commands)
    _require_active_day(ctx, batch)
    _require_unique(batch)
    prepared: list[tuple[ResolveChargeback, tuple[Any, ...], float, float]] = []
    results: list[CommandResult] = []
    credit_ids: set[str] = set()
    for command in batch:
        if command.resolution not in {"accepted", "upheld", "reversed"}:
            raise StructuralViolation(
                f"unknown chargeback resolution {command.resolution!r}"
            )
        if command.resolution == "reversed" and abs(command.amount) > 0.005:
            raise StructuralViolation(
                f"reversed chargeback {command.chargeback_id} must have zero amount"
            )
        row = ctx.conn.execute(
            "SELECT c.status, c.amount, c.invoice_id, c.account_id, "
            "c.wholesale_order_id, i.amount, coalesce(i.amount_paid, 0), "
            "coalesce(i.amount_credited, 0), i.invoice_date, "
            "coalesce(c.resolution_amount, 0) "
            "FROM wholesale.chargebacks c JOIN finance.ar_invoices i "
            "ON i.invoice_id = c.invoice_id WHERE c.chargeback_id = ?",
            [command.chargeback_id],
        ).fetchone()
        if row is None:
            raise StructuralViolation(f"unknown chargeback {command.chargeback_id}")
        if row[0] == command.resolution:
            expected_amount = (
                0.0
                if command.resolution == "reversed"
                else money(command.amount)
            )
            if money(row[9]) != money(expected_amount):
                raise ValueError(
                    "chargeback resolution replay changed amount: "
                    f"{command.chargeback_id}"
                )
            results.append(_replay(command.chargeback_id, row[0]))
            continue
        legal = (
            command.resolution == "accepted" and row[0] == "open"
        ) or (
            command.resolution in {"upheld", "reversed"} and row[0] == "disputed"
        )
        if not legal:
            raise StructuralViolation(
                f"chargeback {command.chargeback_id} cannot move "
                f"{row[0]} -> {command.resolution}"
            )
        amount = 0.0 if command.resolution == "reversed" else money(command.amount)
        if command.resolution != "reversed" and (
            amount <= 0 or amount > money(row[1]) + 0.005
        ):
            raise StructuralViolation(
                f"chargeback {command.chargeback_id} has invalid resolution amount"
            )
        open_ar = max(
            0.0, money(float(row[5]) - float(row[6]) - float(row[7]))
        )
        ar_amount = min(open_ar, amount)
        cash_amount = money(amount - ar_amount)
        for suffix, component in (("AR", ar_amount), ("CASH", cash_amount)):
            if component <= 0.005:
                continue
            credit_id = f"CC-CB-{command.chargeback_id}-{suffix}"
            if credit_id in credit_ids or ctx.conn.execute(
                "SELECT 1 FROM finance.customer_credits WHERE credit_id = ?",
                [credit_id],
            ).fetchone():
                raise ValueError(f"customer credit ID collision: {credit_id}")
            credit_ids.add(credit_id)
        prepared.append((command, row, ar_amount, cash_amount))

    checkpoint = ledger_checkpoint(ctx)
    links: list[O2CJournalLink] = []
    expense_total = ar_total = cash_total = 0.0
    try:
        for command, row, ar_amount, cash_amount in prepared:
            cause = _cause(command, row[4])
            credit_id: str | None = None
            for suffix, component, credit_type in (
                ("AR", ar_amount, "ar_credit"),
                ("CASH", cash_amount, "cash_refund"),
            ):
                if component <= 0.005:
                    continue
                current_credit_id = f"CC-CB-{command.chargeback_id}-{suffix}"
                credit_id = credit_id or current_credit_id
                ctx.conn.execute(
                    "INSERT INTO finance.customer_credits "
                    "(credit_id, sim_date, credit_date, source_type, source_id, "
                    "source_from_status, source_to_status, account_id, order_id, "
                    "invoice_id, credit_type, amount, tax_amount, status, "
                    "causation_type, causation_id, correlation_id) "
                    "VALUES (?, ?, ?, 'chargeback', ?, ?, ?, ?, ?, ?, ?, ?, 0, "
                    "'posted', ?, ?, ?)",
                    [
                        current_credit_id,
                        command.sim_date,
                        command.sim_date,
                        command.chargeback_id,
                        row[0],
                        command.resolution,
                        row[3],
                        row[4],
                        row[2],
                        credit_type,
                        component,
                        *cause,
                    ],
                )
                links.append(
                    O2CJournalLink(
                        link_id=f"O2CL-CREDIT-{current_credit_id}",
                        sim_date=command.sim_date,
                        transition_type="chargeback_resolved",
                        document_type="customer_credit",
                        document_id=current_credit_id,
                        cash_delta=-component if credit_type == "cash_refund" else 0,
                        ar_delta=-component if credit_type == "ar_credit" else 0,
                        chargeback_delta=component,
                        causation_type=cause[0],
                        causation_id=cause[1],
                        correlation_id=cause[2],
                    )
                )
            if ar_amount > 0.005:
                credited = money(float(row[7]) + ar_amount)
                status = _invoice_status(float(row[5]), float(row[6]), credited)
                ctx.conn.execute(
                    "UPDATE finance.ar_invoices SET amount_credited = ?, "
                    "status = ?, paid_date = CASE WHEN ? = 'paid' THEN ? "
                    "ELSE paid_date END, days_outstanding = ? WHERE invoice_id = ?",
                    [
                        credited,
                        status,
                        status,
                        command.sim_date,
                        (command.sim_date - row[8]).days,
                        row[2],
                    ],
                )
            amount = money(ar_amount + cash_amount)
            ctx.conn.execute(
                "UPDATE wholesale.chargebacks SET status = ?, resolved_date = ?, "
                "resolution = ?, resolution_amount = ?, credit_id = ?, "
                "causation_type = ?, causation_id = ?, correlation_id = ? "
                "WHERE chargeback_id = ?",
                [
                    command.resolution,
                    command.sim_date,
                    command.resolution,
                    amount,
                    credit_id,
                    *cause,
                    command.chargeback_id,
                ],
            )
            expense_total += amount
            ar_total += ar_amount
            cash_total += cash_amount
            results.append(_changed(command.chargeback_id, row[0], command.resolution))
        if links:
            journal_id = post_o2c_batch(
                ctx,
                journal_kind="o2c_chargeback_resolution_batch",
                lines=[
                    ("6400", money(expense_total)),
                    ("1100", -money(ar_total)),
                    ("1000", -money(cash_total)),
                ],
                memo=f"chargeback rulings ({len(prepared)} chargebacks)",
                batch_id=f"CHARGEBACK-{batch[0].sim_date:%Y%m%d}",
                links=links,
                cash_bucket="cash_in_wholesale_ar" if cash_total > 0.005 else None,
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
    "DisputeChargeback",
    "OpenChargeback",
    "ResolveChargeback",
    "ShipmentChargebackAssessment",
    "dispute_chargebacks",
    "open_chargebacks",
    "resolve_chargebacks",
    "settle_shipment_chargebacks",
]
