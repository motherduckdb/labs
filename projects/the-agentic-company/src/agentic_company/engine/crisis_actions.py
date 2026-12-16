"""Daily realization of priced crisis-action commitments."""

from __future__ import annotations

from datetime import timedelta

from agentic_company.engine.context import DayContext
from agentic_company.erp import audit

SEVERANCE_WEEKS = 10.0
MORALE_SHOCK_DAYS = 56


def run_day(ctx: DayContext) -> None:
    _execute_headcount_reductions(ctx)
    _post_payables_extension_fees(ctx)
    _post_commitment_change_fees(ctx)
    _post_qualification_costs(ctx)
    _complete_supplier_qualifications(ctx)
    _expire_payables_prices(ctx)


def _execute_headcount_reductions(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        """
        SELECT r.reduction_id, r.department_id, r.requested_heads
        FROM hr.headcount_reductions r
        JOIN hr.departments d ON d.department_id = r.department_id
        WHERE r.status = 'approved' AND r.ruled_date <= ?
        ORDER BY r.reduction_id
        """,
        [ctx.sim_date],
    ).fetchall()
    for reduction_id, department_id, requested in rows:
        live_heads, stored_salary = ctx.conn.execute(
            "SELECT coalesce(current_headcount, 0), coalesce(avg_salary, 0) "
            "FROM hr.departments WHERE department_id = ?",
            [department_id],
        ).fetchone()
        actual = min(max(0, int(requested)), max(0, int(live_heads)))
        salary = float(stored_salary or 0.0)
        if salary <= 0:
            salary = float(
                ctx.params.hr.salary_by_department.get(
                    department_id, ctx.params.hr.default_salary
                )
            )
        severance = round(actual * salary * SEVERANCE_WEEKS / 52.0, 2)
        morale_end = ctx.sim_date + timedelta(days=MORALE_SHOCK_DAYS)
        ctx.conn.execute(
            "UPDATE hr.departments SET current_headcount = "
            "greatest(0, coalesce(current_headcount, 0) - ?) "
            "WHERE department_id = ?",
            [actual, department_id],
        )
        ctx.conn.execute(
            """
            UPDATE hr.headcount_reductions
            SET status = 'executed', executed_date = ?, actual_heads = ?,
                average_salary = ?, severance_cost = ?, morale_effect_end = ?
            WHERE reduction_id = ?
            """,
            [ctx.sim_date, actual, salary, severance, morale_end, reduction_id],
        )
        if severance > 0:
            ctx.ledger.post(
                "headcount_reduction_severance",
                [("6100", severance), ("1000", -severance)],
                memo=f"10 weeks severance for {actual} {department_id} head(s)",
                ref_type="headcount_reduction",
                ref_id=reduction_id,
                cash_bucket="cash_out_payroll",
                causation_type="finance_ruling",
                causation_id=reduction_id,
                correlation_id=reduction_id,
            )
        audit.record_event(
            ctx.conn,
            event_id=f"EVT-RIF-EXECUTED-{reduction_id}",
            sim_date=ctx.sim_date,
            workflow="hire_to_retire",
            event_type="headcount_reduction_executed",
            actor_type="system",
            actor_id="hr_engine",
            causation_type="approved_request",
            causation_id=reduction_id,
            correlation_id=reduction_id,
            document_type="headcount_reduction",
            document_id=reduction_id,
            from_status="approved",
            to_status="executed",
            outcome="accepted",
            reason_code="severance_posted",
        )
        ctx.metrics["headcount_reduced"] = (
            ctx.metrics.get("headcount_reduced", 0) + actual
        )
        ctx.metrics["severance_cost"] = (
            ctx.metrics.get("severance_cost", 0.0) + severance
        )


def _post_payables_extension_fees(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        "SELECT agreement_id, extension_fee, supplier_id "
        "FROM finance.payables_terms_agreements "
        "WHERE sim_date = ? AND status = 'active' ORDER BY agreement_id",
        [ctx.sim_date],
    ).fetchall()
    for agreement_id, fee, supplier_id in rows:
        amount = round(float(fee or 0.0), 2)
        if amount <= 0 or _already_posted(
            ctx, "payables_terms_agreement", agreement_id
        ):
            continue
        ctx.ledger.post(
            "payables_terms_fee",
            [("6600", amount), ("1000", -amount)],
            memo=f"fee for negotiated supplier terms with {supplier_id}",
            ref_type="payables_terms_agreement",
            ref_id=agreement_id,
            cash_bucket="cash_out_opex",
            causation_type="negotiation",
            causation_id=agreement_id,
            correlation_id=agreement_id,
        )


def _post_commitment_change_fees(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        "SELECT change_id, chargeback_amount, account_id "
        "FROM wholesale.commitment_changes "
        "WHERE sim_date = ? AND status = 'accepted' ORDER BY change_id",
        [ctx.sim_date],
    ).fetchall()
    for change_id, chargeback, account_id in rows:
        amount = round(float(chargeback or 0.0), 2)
        if amount <= 0 or _already_posted(ctx, "commitment_change", change_id):
            continue
        ctx.ledger.post(
            "commitment_change_chargeback",
            [("6400", amount), ("1000", -amount)],
            memo=f"negotiated commitment reduction chargeback — {account_id}",
            ref_type="commitment_change",
            ref_id=change_id,
            cash_bucket="cash_out_opex",
            causation_type="negotiation",
            causation_id=change_id,
            correlation_id=change_id,
        )


def _post_qualification_costs(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        """
        SELECT qualification_id, sampling_fee, tooling_transfer_cost, supplier_id
        FROM ops.supplier_qualifications
        WHERE request_date = ? AND status IN ('pending', 'completed')
        ORDER BY qualification_id
        """,
        [ctx.sim_date],
    ).fetchall()
    for qualification_id, sample_fee, tooling_cost, supplier_id in rows:
        sample = round(float(sample_fee or 0.0), 2)
        tooling = round(float(tooling_cost or 0.0), 2)
        if sample > 0 and not _already_posted(
            ctx, "supplier_qualification_sample", qualification_id
        ):
            ctx.ledger.post(
                "supplier_qualification_sample",
                [("6600", sample), ("1000", -sample)],
                memo=f"supplier qualification samples — {supplier_id}",
                ref_type="supplier_qualification_sample",
                ref_id=qualification_id,
                cash_bucket="cash_out_opex",
                causation_type="negotiation",
                causation_id=qualification_id,
                correlation_id=qualification_id,
            )
        if tooling > 0 and not _already_posted(
            ctx, "supplier_qualification_tooling", qualification_id
        ):
            ctx.ledger.post(
                "supplier_qualification_tooling",
                [("1500", tooling), ("1000", -tooling)],
                memo=f"tooling transfer for supplier qualification — {supplier_id}",
                ref_type="supplier_qualification_tooling",
                ref_id=qualification_id,
                cash_bucket="cash_out_capex",
                causation_type="negotiation",
                causation_id=qualification_id,
                correlation_id=qualification_id,
            )


def _complete_supplier_qualifications(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        """
        SELECT qualification_id, decision_id, sku, supplier_id, unit_cost, moq_units,
               lead_time_days, deposit_pct, payment_terms_days
        FROM ops.supplier_qualifications
        WHERE status = 'pending' AND completion_date <= ?
        ORDER BY qualification_id
        """,
        [ctx.sim_date],
    ).fetchall()
    for (
        qualification_id,
        decision_id,
        sku,
        supplier_id,
        unit_cost,
        moq,
        lead_time,
        deposit_pct,
        payment_terms,
    ) in rows:
        ctx.conn.execute(
            """
            INSERT INTO catalog.sku_supplier_terms
            (sku, supplier_id, quote_id, moq_units, lead_time_days, deposit_pct,
             payment_terms_days, effective_date, status, unit_cost)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
            ON CONFLICT (sku, supplier_id) DO UPDATE SET
                quote_id = excluded.quote_id,
                moq_units = excluded.moq_units,
                lead_time_days = excluded.lead_time_days,
                deposit_pct = excluded.deposit_pct,
                payment_terms_days = excluded.payment_terms_days,
                effective_date = excluded.effective_date,
                status = excluded.status,
                unit_cost = excluded.unit_cost
            """,
            [
                sku,
                supplier_id,
                qualification_id,
                moq,
                lead_time,
                deposit_pct,
                payment_terms,
                ctx.sim_date,
                unit_cost,
            ],
        )
        ctx.conn.execute(
            "UPDATE ops.supplier_qualifications SET status = 'completed', "
            "completed_date = ? WHERE qualification_id = ?",
            [ctx.sim_date, qualification_id],
        )
        audit.record_event(
            ctx.conn,
            event_id=f"EVT-SUPPLIER-QUALIFIED-{qualification_id}",
            sim_date=ctx.sim_date,
            workflow="product_lifecycle",
            event_type="supplier_qualification_completed",
            actor_type="system",
            actor_id="qualification_engine",
            causation_type="qualification",
            causation_id=qualification_id,
            correlation_id=decision_id,
            document_type="supplier_qualification",
            document_id=qualification_id,
            from_status="pending",
            to_status="completed",
            outcome="accepted",
            reason_code="supplier_terms_materialized",
        )


def _expire_payables_prices(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        "SELECT agreement_id, supplier_id, deposit_pct_delta, "
        "prior_supplier_deposit_pct, effective_date "
        "FROM finance.payables_terms_agreements "
        "WHERE status = 'active' AND validity_end_date < ? "
        "ORDER BY agreement_id",
        [ctx.sim_date],
    ).fetchall()
    for agreement_id, supplier_id, delta, prior_deposit, effective_date in rows:
        amount = max(0.0, float(delta or 0.0))
        if amount > 0:
            ctx.conn.execute(
                "UPDATE catalog.suppliers SET deposit_pct = ? "
                "WHERE supplier_id = ?",
                [prior_deposit, supplier_id],
            )
            ctx.conn.execute(
                "UPDATE catalog.sku_supplier_terms SET deposit_pct = "
                "greatest(0.0, coalesce(deposit_pct, 0.0) - ?) "
                "WHERE supplier_id = ? AND status = 'active' "
                "AND effective_date <= ?",
                [amount, supplier_id, effective_date],
            )
        ctx.conn.execute(
            "UPDATE finance.payables_terms_agreements SET status = 'expired' "
            "WHERE agreement_id = ?",
            [agreement_id],
        )
        audit.record_event(
            ctx.conn,
            event_id=f"EVT-PAYABLES-TERMS-EXPIRED-{agreement_id}",
            sim_date=ctx.sim_date,
            workflow="finance_controls",
            event_type="payables_terms_expired",
            actor_type="system",
            actor_id="finance_engine",
            causation_type="agreement",
            causation_id=agreement_id,
            correlation_id=agreement_id,
            document_type="payables_terms_agreement",
            document_id=agreement_id,
            from_status="active",
            to_status="expired",
            outcome="accepted",
            reason_code="validity_elapsed",
        )


def _already_posted(ctx: DayContext, ref_type: str, ref_id: str) -> bool:
    if ref_id in ctx.ledger.pending_reference_ids(ref_type):
        return True
    return bool(
        ctx.conn.execute(
            "SELECT 1 FROM finance.gl_entries WHERE ref_type = ? "
            "AND ref_id = ? LIMIT 1",
            [ref_type, ref_id],
        ).fetchone()
    )


__all__ = ["MORALE_SHOCK_DAYS", "SEVERANCE_WEEKS", "run_day"]
