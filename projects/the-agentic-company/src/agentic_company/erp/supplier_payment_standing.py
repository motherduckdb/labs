"""Supplier payment-standing and credit-hold consequences."""

from __future__ import annotations

from datetime import timedelta

from agentic_company.engine.context import DayContext
from agentic_company.erp.procure_to_pay import ReasonCode, _audit


def update_supplier_payment_standing(ctx: DayContext) -> None:
    """Apply today's supplier-payment consequences and credit-hold lifecycle."""
    policy = ctx.params.backoffice
    grace_days = int(policy.supplier_payment_grace_days)
    payment_stats = {
        str(supplier_id): (int(late or 0), int(on_time or 0))
        for supplier_id, late, on_time in ctx.conn.execute(
            """
            SELECT b.supplier_id,
                   count(*) FILTER (
                       WHERE date_diff('day', b.due_date, p.payment_date) > ?
                   )::BIGINT AS late,
                   count(*) FILTER (
                       WHERE date_diff('day', b.due_date, p.payment_date) <= ?
                   )::BIGINT AS on_time
            FROM finance.ap_payments p
            JOIN finance.ap_bills b USING (bill_id)
            WHERE p.payment_date = ? AND b.supplier_id IS NOT NULL
              AND p.status = 'posted'
            GROUP BY b.supplier_id
            """,
            [grace_days, grace_days, ctx.sim_date],
        ).fetchall()
    }
    overdue = {
        str(supplier_id): int(bills or 0)
        for supplier_id, bills in ctx.conn.execute(
            """
            SELECT supplier_id, count(*)::BIGINT
            FROM finance.ap_bills
            WHERE supplier_id IS NOT NULL
              AND status IN ('open', 'partially_paid')
              AND due_date < ?
            GROUP BY supplier_id
            """,
            [ctx.sim_date],
        ).fetchall()
    }
    suppliers = ctx.conn.execute(
        """
        SELECT supplier_id, coalesce(payment_standing, 1.0),
               coalesce(credit_hold, false), credit_hold_since,
               credit_hold_release_date
        FROM catalog.suppliers
        ORDER BY supplier_id
        """
    ).fetchall()
    for (
        supplier_id,
        prior_standing,
        prior_hold,
        prior_hold_since,
        prior_release_date,
    ) in suppliers:
        late, on_time = payment_stats.get(str(supplier_id), (0, 0))
        standing = min(
            1.0,
            max(
                0.0,
                float(prior_standing)
                - late * policy.supplier_late_payment_penalty
                + on_time * policy.supplier_on_time_payment_recovery,
            ),
        )
        hold = bool(prior_hold)
        hold_since = prior_hold_since
        release_date = prior_release_date
        reason: str | None = (
            ReasonCode.SUPPLIER_CREDIT_HOLD.value if hold else None
        )
        event_outcome: tuple[str, ReasonCode] | None = None
        if not hold and standing < policy.supplier_credit_hold_threshold:
            hold = True
            hold_since = ctx.sim_date
            release_date = ctx.sim_date + timedelta(
                days=int(policy.supplier_credit_hold_cooldown_days)
            )
            reason = ReasonCode.SUPPLIER_CREDIT_HOLD.value
            event_outcome = ("started", ReasonCode.SUPPLIER_CREDIT_HOLD)
        elif (
            hold
            and overdue.get(str(supplier_id), 0) == 0
            and release_date is not None
            and ctx.sim_date >= release_date
        ):
            hold = False
            standing = max(standing, policy.supplier_credit_hold_threshold)
            hold_since = None
            release_date = None
            reason = None
            event_outcome = ("cleared", ReasonCode.APPLIED)

        ctx.conn.execute(
            """
            UPDATE catalog.suppliers
            SET payment_standing = ?, credit_hold = ?,
                credit_hold_since = ?, credit_hold_release_date = ?,
                credit_hold_reason = ?
            WHERE supplier_id = ?
            """,
            [
                round(standing, 6),
                hold,
                hold_since,
                release_date,
                reason,
                supplier_id,
            ],
        )
        if event_outcome is None:
            continue
        state, event_reason = event_outcome
        _audit(
            ctx.conn,
            event_id=(
                f"EVT-P2P-SUPPLIER-CREDIT-HOLD-"
                f"{supplier_id}-{ctx.sim_date:%Y%m%d}-{state.upper()}"
            ),
            sim_date=ctx.sim_date,
            event_type="supplier_credit_hold",
            actor_type="system",
            actor_id="finance_capacity",
            causation_type="payment_history",
            causation_id=f"supplier_payment_standing:{supplier_id}",
            correlation_id=str(supplier_id),
            document_type="supplier",
            document_id=str(supplier_id),
            accepted=True,
            reason=event_reason,
            from_status="credit_hold" if prior_hold else "open_terms",
            to_status="open_terms" if state == "cleared" else "credit_hold",
            detail={
                "payment_standing_before": float(prior_standing),
                "payment_standing_after": standing,
                "late_payments_today": late,
                "on_time_payments_today": on_time,
                "overdue_bills": overdue.get(str(supplier_id), 0),
                "release_date": release_date,
            },
        )
