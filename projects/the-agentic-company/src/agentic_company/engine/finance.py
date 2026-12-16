"""Cash, working capital, debt, and the daily financial rollups.

Everything reported here is *derived from the general ledger* rather than
accumulated alongside it: `pnl_daily` is a group-by over the day's
`gl_entries`, and `cash_daily` is built from the cash buckets each journal
declared. If a generator forgets to post, the rollup shows it, which is what
makes the sanity suite's "cash is traceable" check meaningful.

Two entry points, mirroring the warehouse:

    run_day(ctx)    -> collections, payments, interest, depreciation, G&A
    close_day(ctx)  -> revolver top-up, flush the ledger, write the rollups

The P&L and cash rollups are here because they read the ledger this module
posts. The KPI close is not: it measures rows every generator has already
written and posts nothing, so it lives in :mod:`engine.finance_kpis` and is
called from :func:`close_day` last.
"""

from __future__ import annotations

from agentic_company.engine.context import DayContext
from agentic_company.engine.backoffice_capacity import (
    finance_administration_load,
    load_for,
)
from agentic_company.engine.finance_kpis import write_kpis
from agentic_company.engine.operational_visibility import write_supplier_risk_daily
from agentic_company.engine.simtime import is_month_end, is_month_start
from agentic_company.erp import procure_to_pay_daily
from agentic_company.erp.audit import record_event
from agentic_company.erp.order_to_cash_resolution_accounting import (
    WholesaleCollection,
    collect_wholesale_receivables,
)

# account_code -> pnl_daily column
PNL_MAP: dict[str, str] = {
    "4000": "dtc_revenue",
    "4150": "dtc_revenue",
    "4100": "wholesale_revenue",
    "4200": "discounts",
    "4300": "returns_allowance",
    "5000": "cogs",
    "5100": "cogs",
    "6000": "marketing_spend",
    "6100": "payroll",
    "6200": "warehouse_cost",
    "6250": "warehouse_cost",
    "6300": "freight_cost",
    "6310": "freight_cost",
    "6311": "freight_cost",
    "6320": "freight_cost",
    "6321": "freight_cost",
    "6400": "chargebacks",
    "6500": "other_opex",
    "6600": "other_opex",
    "7000": "depreciation",
    "7100": "interest_expense",
    "8000": "other_income",
    "8100": "other_income",
    "8200": "other_income",
    "8300": "other_income",
}

# Accounts whose natural balance is a credit, so their net debit must be flipped
# to read as a positive figure on the P&L.
#
# Contra-expense accounts (6321) are deliberately absent. They map into an
# *expense* column, where the unflipped net debit already carries the right
# sign: debits add cost, credits reduce it. Flipping one as well made a recovery
# increase the expense it was reversing.
CREDIT_BALANCE_CODES = {"4000", "4100", "4150", "8000", "8100", "8200", "8300"}


def run_day(ctx: DayContext) -> None:
    item_budget = _finance_item_capacity(ctx)
    ap_items = _pay_payables(ctx, item_budget=item_budget)
    _collect_receivables(
        ctx,
        item_budget=max(0, item_budget - ap_items),
    )
    _accrue_interest(ctx)
    if is_month_start(ctx.sim_date):
        _pay_accrued_interest(ctx)
    if ctx.sim_date.day == int(ctx.params.finance.tax_remittance_day):
        _remit_sales_tax(ctx)
    _depreciate(ctx)
    _general_admin(ctx)


def close_day(ctx: DayContext) -> None:
    _manage_revolver(ctx)
    if is_month_end(ctx.sim_date):
        _month_close(ctx)
    ctx.ledger.flush(ctx.conn)
    _write_pnl(ctx)
    _write_cash(ctx)
    write_kpis(ctx)
    write_supplier_risk_daily(ctx.conn, ctx.sim_date)


def assert_cash_rollforward_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Stop the day if its cash close disagrees with history or the GL."""
    current = conn.execute(
        "SELECT opening_cash, net_change, closing_cash "
        "FROM finance.cash_daily WHERE sim_date = ?",
        [sim_date],
    ).fetchone()
    if current is None:
        raise RuntimeError(f"cash close missing for {sim_date}")

    opening, net_change, closing = (float(value or 0.0) for value in current)
    prior = conn.execute(
        "SELECT sim_date, closing_cash FROM finance.cash_daily "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if prior is not None and abs(opening - float(prior[1] or 0.0)) > 0.02:
        raise RuntimeError(
            f"cash roll-forward broke on {sim_date}: opening {opening:.2f} "
            f"does not match {prior[0]} close {float(prior[1] or 0.0):.2f}"
        )

    daily_gl, cumulative_gl = conn.execute(
        """
        SELECT
          coalesce(sum(debit - credit) FILTER (WHERE sim_date = ?), 0),
          coalesce(sum(debit - credit) FILTER (WHERE sim_date <= ?), 0)
        FROM finance.gl_entries
        WHERE account_code = '1000'
        """,
        [sim_date, sim_date],
    ).fetchone()
    if abs(net_change - float(daily_gl or 0.0)) > 0.02:
        raise RuntimeError(
            f"cash trace broke on {sim_date}: statement change {net_change:.2f} "
            f"does not match GL cash movement {float(daily_gl or 0.0):.2f}"
        )
    if abs(closing - float(cumulative_gl or 0.0)) > 0.02:
        raise RuntimeError(
            f"cash balance broke on {sim_date}: statement close {closing:.2f} "
            f"does not match cumulative GL cash {float(cumulative_gl or 0.0):.2f}"
        )


def assert_cash_history_consistent(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Audit every closed day before resume or publication."""
    broken_rollforward = conn.execute(
        """
        WITH closes AS (
            SELECT sim_date, opening_cash,
                   lag(closing_cash) OVER (ORDER BY sim_date) AS prior_close
            FROM finance.cash_daily
        )
        SELECT sim_date, opening_cash, prior_close
        FROM closes
        WHERE prior_close IS NOT NULL
          AND abs(opening_cash - prior_close) > 0.02
        ORDER BY sim_date
        LIMIT 1
        """
    ).fetchone()
    if broken_rollforward is not None:
        raise RuntimeError(
            f"cash roll-forward broke on {broken_rollforward[0]}: opening "
            f"{float(broken_rollforward[1] or 0.0):.2f} does not match prior "
            f"close {float(broken_rollforward[2] or 0.0):.2f}"
        )

    untraced_day = conn.execute(
        """
        WITH gl AS (
            SELECT sim_date, sum(debit - credit) AS cash_delta
            FROM finance.gl_entries
            WHERE account_code = '1000'
            GROUP BY sim_date
        )
        SELECT coalesce(c.sim_date, gl.sim_date), c.net_change, gl.cash_delta
        FROM finance.cash_daily c
        FULL OUTER JOIN gl USING (sim_date)
        WHERE c.sim_date IS NULL OR gl.sim_date IS NULL
           OR abs(c.net_change - gl.cash_delta) > 0.02
        ORDER BY 1
        LIMIT 1
        """
    ).fetchone()
    if untraced_day is not None:
        raise RuntimeError(
            f"cash trace broke on {untraced_day[0]}: statement change "
            f"{float(untraced_day[1] or 0.0):.2f} does not match GL cash "
            f"movement {float(untraced_day[2] or 0.0):.2f}"
        )

    latest = conn.execute(
        """
        SELECT
          (SELECT closing_cash FROM finance.cash_daily
           ORDER BY sim_date DESC LIMIT 1),
          (SELECT coalesce(sum(debit - credit), 0)
           FROM finance.gl_entries WHERE account_code = '1000')
        """
    ).fetchone()
    if latest[0] is not None and abs(
        float(latest[0] or 0.0) - float(latest[1] or 0.0)
    ) > 0.02:
        raise RuntimeError(
            f"cash balance broke: latest statement close "
            f"{float(latest[0] or 0.0):.2f} does not match cumulative GL cash "
            f"{float(latest[1] or 0.0):.2f}"
        )


# ---------------------------------------------------------------- receivables


def _finance_item_capacity(ctx: DayContext) -> int:
    load = load_for(ctx.conn, ctx.sim_date, "DEPT-FINANCE")
    if load is not None:
        settlement_capacity = load.workload_detail.get("settlement_capacity")
        return max(
            0,
            int(load.capacity if settlement_capacity is None else settlement_capacity),
        )
    row = ctx.conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = 'DEPT-FINANCE'"
    ).fetchone()
    heads = int(row[0] or 0) if row else 0
    params = ctx.params.backoffice
    gross_capacity = heads * params.finance_items_per_head_day
    administration = finance_administration_load(
        ctx.conn,
        ctx.sim_date,
        params,
    )
    return max(
        0,
        int(
            gross_capacity
            - administration.workload_slots(params.finance_items_per_head_day)
        ),
    )


def _collect_receivables(
    ctx: DayContext,
    *,
    item_budget: int | None = None,
) -> None:
    rows = ctx.conn.execute(
        "SELECT invoice_id, amount, coalesce(amount_paid, 0), "
        "coalesce(amount_credited, 0), due_date "
        "FROM finance.ar_invoices "
        "WHERE status IN ('open', 'partially_paid') AND due_date <= ? "
        "ORDER BY due_date, invoice_id",
        [ctx.sim_date],
    ).fetchall()
    if not rows:
        return

    rng = ctx.rng("ar_collection")
    fp = ctx.params.finance
    commands: list[WholesaleCollection] = []
    budget = len(rows) if item_budget is None else max(0, int(item_budget))
    for invoice_id, amount, paid, credited, due_date in rows[budget:]:
        record_event(
            ctx.conn,
            event_id=(
                f"EVT-FINANCE-AR-CAPACITY-{invoice_id}-"
                f"{ctx.sim_date:%Y%m%d}"
            ),
            sim_date=ctx.sim_date,
            workflow="order_to_cash",
            event_type="collect_wholesale_receivable",
            actor_type="system",
            actor_id="finance_capacity",
            causation_type="capacity_policy",
            causation_id=f"finance_item_budget:{ctx.sim_date}",
            correlation_id=str(invoice_id),
            document_type="ar_invoice",
            document_id=str(invoice_id),
            from_status="open",
            to_status="open",
            outcome="deferred",
            reason_code="deferred_capacity",
            detail={
                "days_past_due": (ctx.sim_date - due_date).days,
                "item_budget": budget,
            },
        )
    if len(rows) > budget:
        ctx.metrics["ar_deferred_capacity_invoices"] = len(rows) - budget

    for invoice_id, amount, paid, credited, due_date in rows[:budget]:
        days_past_due = (ctx.sim_date - due_date).days
        # A slow payer drifts; everyone settles once they are far enough past due.
        pay_probability = 0.55 if rng.random() > fp.ar_late_probability else 0.15
        if days_past_due >= fp.ar_payment_jitter_days * 2:
            pay_probability = 1.0
        if rng.random() > pay_probability:
            continue
        open_amount = max(
            0.0,
            round(float(amount) - float(paid) - float(credited), 2),
        )
        if open_amount <= 0.005:
            continue
        commands.append(
            WholesaleCollection(
                command_id=f"COLLECT-{invoice_id}-{ctx.sim_date:%Y%m%d}",
                sim_date=ctx.sim_date,
                invoice_id=invoice_id,
                amount=open_amount,
                causation_type="schedule",
                causation_id=f"AR-DUE-{invoice_id}-{ctx.sim_date:%Y%m%d}",
                correlation_id=invoice_id,
            )
        )
    collect_wholesale_receivables(ctx, commands)


def _pay_payables(
    ctx: DayContext,
    *,
    item_budget: int | None = None,
) -> int:
    procure_to_pay_daily.pay_due_bills(ctx, item_budget=item_budget)
    procure_to_pay_daily.update_supplier_payment_standing(ctx)
    return int(ctx.metrics.get("finance_ap_items_processed", 0))


# ---------------------------------------------------------------- debt


# A facility in one of these states is finished; nothing further accrues on it.
SETTLED_FACILITY_STATUSES = ("repaid", "closed", "cancelled")


def expire_matured_facilities(ctx: DayContext) -> None:
    """Retire facilities that have run past their maturity date.

    Maturity used to be decorative: a facility stayed `active` forever and the
    cash statement kept advertising its full limit, so the company appeared to
    have borrowing capacity that had actually lapsed. Expiring removes the
    *availability* only — any outstanding balance is still owed, still accrues
    interest, and still has to be repaid.
    """
    matured = ctx.conn.execute(
        "SELECT facility_id, facility_type, coalesce(outstanding_balance, 0) "
        "FROM finance.debt_facilities "
        "WHERE coalesce(status, 'active') = 'active' AND maturity_date IS NOT NULL "
        "  AND maturity_date < ? ORDER BY facility_id",
        [ctx.sim_date],
    ).fetchall()
    if not matured:
        return

    ctx.conn.execute(
        "UPDATE finance.debt_facilities SET status = 'expired' "
        "WHERE coalesce(status, 'active') = 'active' AND maturity_date IS NOT NULL "
        "  AND maturity_date < ?",
        [ctx.sim_date],
    )
    for facility_id, facility_type, balance in matured:
        ctx.tick.warnings.append(
            f"{ctx.sim_date}: {facility_type or 'facility'} {facility_id} passed maturity and "
            f"is no longer available (outstanding {float(balance):,.0f} still owed)"
        )
    ctx.metrics["facilities_expired"] = len(matured)


def _facilities(ctx: DayContext) -> list[tuple]:
    """Every facility still carrying a balance, expired or not — you still owe it."""
    placeholders = ", ".join("?" * len(SETTLED_FACILITY_STATUSES))
    return ctx.conn.execute(
        "SELECT facility_id, facility_type, coalesce(outstanding_balance, 0), "
        "       coalesce(interest_rate, 0) FROM finance.debt_facilities "
        f"WHERE coalesce(status, 'active') NOT IN ({placeholders}) ORDER BY facility_id",
        list(SETTLED_FACILITY_STATUSES),
    ).fetchall()


def _live_revolvers(ctx: DayContext) -> list[tuple]:
    """Revolvers that can still be drawn on today: active and not yet matured."""
    return ctx.conn.execute(
        "SELECT facility_id, coalesce(principal, 0), coalesce(outstanding_balance, 0), "
        "       coalesce(drawn_amount, 0) FROM finance.debt_facilities "
        "WHERE facility_type = 'revolver' AND coalesce(status, 'active') = 'active' "
        "  AND (maturity_date IS NULL OR maturity_date >= ?) ORDER BY facility_id",
        [ctx.sim_date],
    ).fetchall()


def revolver_capacity(ctx: DayContext) -> tuple[float, float]:
    """`(limit, drawn)` across live revolvers.

    The limit comes from the facility rows, not `params.finance.revolver_limit`
    — the param is only a fallback for a company that has no revolver row at
    all. Reporting the param meant an expired or repriced line kept showing its
    original headroom on the cash statement.
    """
    live = _live_revolvers(ctx)
    if not live:
        return 0.0, 0.0
    limit = sum(float(row[1]) for row in live)
    drawn = sum(float(row[2]) for row in live)
    return limit, drawn


def _accrue_interest(ctx: DayContext) -> None:
    delta = ctx.params.macro.interest_rate_delta
    total = 0.0
    for _facility_id, _kind, balance, rate in _facilities(ctx):
        if balance <= 0:
            continue
        total += float(balance) * (float(rate) + delta) / 365.0
    if total <= 0.005:
        return
    total = round(total, 2)
    ctx.ledger.post(
        "interest_accrual",
        [("7100", total), ("2300", -total)],
        memo="daily interest accrual",
        ref_type="interest",
        ref_id=f"INTEREST-ACCRUAL-{ctx.sim_date:%Y%m%d}",
        causation_type="schedule",
        causation_id=f"INTEREST-ACCRUAL-{ctx.sim_date:%Y%m%d}",
        correlation_id=f"INTEREST-{ctx.sim_date:%Y%m}",
    )


def _pay_accrued_interest(ctx: DayContext) -> None:
    balance = _account_balance(ctx, "2300")
    if balance <= 0.005:
        return
    amount = round(balance, 2)
    ctx.ledger.post(
        "interest_payment",
        [("2300", amount), ("1000", -amount)],
        memo="monthly debt service",
        ref_type="interest",
        ref_id=f"INTEREST-PAYMENT-{ctx.sim_date:%Y%m%d}",
        cash_bucket="cash_out_debt_service",
        causation_type="schedule",
        causation_id=f"INTEREST-PAYMENT-{ctx.sim_date:%Y%m%d}",
        correlation_id=f"INTEREST-{ctx.sim_date:%Y%m}",
    )
    ctx.metrics["debt_service"] = amount


def _manage_revolver(ctx: DayContext) -> None:
    """Keep cash above the buffer by drawing on the line — never silently negative."""
    fp = ctx.params.finance
    live = _live_revolvers(ctx)
    cash_now = ctx.opening_cash + ctx.ledger.cash_delta
    increment = max(1.0, fp.revolver_draw_increment)

    if not live:
        # No drawable line at all — a lapsed facility is indistinguishable from
        # never having had one, and that has to be visible rather than silent.
        if cash_now < fp.min_cash_buffer:
            ctx.tick.warnings.append(
                f"{ctx.sim_date}: no live credit facility, cash {cash_now:,.0f} "
                f"below buffer {fp.min_cash_buffer:,.0f}"
            )
            ctx.metrics["liquidity_exhausted"] = 1
        return

    # Draw on the first line with room; repay the most-drawn one first.
    facility_id, principal, balance, drawn = (
        live[0][0],
        float(live[0][1]),
        float(live[0][2]),
        float(live[0][3]),
    )
    for candidate in live:
        if float(candidate[2]) < float(candidate[1]):
            facility_id, principal, balance, drawn = (
                candidate[0],
                float(candidate[1]),
                float(candidate[2]),
                float(candidate[3]),
            )
            break

    if cash_now < fp.min_cash_buffer:
        headroom = max(0.0, principal - balance)
        need = fp.min_cash_buffer - cash_now
        draw = min(headroom, -(-need // increment) * increment)
        if draw <= 0:
            ctx.tick.warnings.append(
                f"{ctx.sim_date}: revolver exhausted, cash {cash_now:,.0f} "
                f"below buffer {fp.min_cash_buffer:,.0f}"
            )
            ctx.metrics["liquidity_exhausted"] = 1
            return
        draw = round(draw, 2)
        ctx.ledger.post(
            "revolver_draw",
            [("1000", draw), ("2510", -draw)],
            memo=f"draw on {facility_id} to hold the cash buffer",
            ref_type="debt_facility",
            ref_id=facility_id,
            cash_bucket="cash_in_financing",
            causation_type="liquidity_policy",
            causation_id=f"REVOLVER-POLICY-{ctx.sim_date:%Y%m%d}",
            correlation_id=facility_id,
        )
        ctx.conn.execute(
            "UPDATE finance.debt_facilities SET outstanding_balance = ?, drawn_amount = ? "
            "WHERE facility_id = ?",
            [round(balance + draw, 2), round(balance + draw, 2), facility_id],
        )
        ctx.metrics["revolver_draw"] = draw
        return

    surplus = cash_now - fp.min_cash_buffer * 2.0
    if balance > 0 and surplus > increment:
        repay = round(min(balance, (surplus // increment) * increment), 2)
        if repay <= 0:
            return
        ctx.ledger.post(
            "revolver_repayment",
            [("2510", repay), ("1000", -repay)],
            memo=f"paydown on {facility_id}",
            ref_type="debt_facility",
            ref_id=facility_id,
            cash_bucket="cash_out_debt_service",
            causation_type="liquidity_policy",
            causation_id=f"REVOLVER-POLICY-{ctx.sim_date:%Y%m%d}",
            correlation_id=facility_id,
        )
        ctx.conn.execute(
            "UPDATE finance.debt_facilities SET outstanding_balance = ?, drawn_amount = ? "
            "WHERE facility_id = ?",
            [round(balance - repay, 2), round(balance - repay, 2), facility_id],
        )
        ctx.metrics["revolver_repayment"] = repay


# ---------------------------------------------------------------- other


def _remit_sales_tax(ctx: DayContext) -> None:
    balance = _account_balance(ctx, "2200")
    if balance <= 0.005:
        return
    amount = round(balance, 2)
    ctx.ledger.post(
        "sales_tax_remittance",
        [("2200", amount), ("1000", -amount)],
        memo="sales tax remitted",
        ref_type="tax",
        ref_id=f"TAX-REMITTANCE-{ctx.sim_date:%Y%m%d}",
        cash_bucket="cash_out_tax",
        causation_type="schedule",
        causation_id=f"TAX-REMITTANCE-{ctx.sim_date:%Y%m%d}",
        correlation_id=f"TAX-{ctx.sim_date:%Y%m}",
    )


def _depreciate(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        "SELECT capex_id, amount, useful_life_months, coalesce(accumulated_depreciation, 0) "
        "FROM finance.capex WHERE capitalized_date <= ? AND coalesce(useful_life_months, 0) > 0",
        [ctx.sim_date],
    ).fetchall()
    if not rows:
        return
    per_month = ctx.params.finance.depreciation_days_per_month
    total = 0.0
    updates = []
    for capex_id, amount, life_months, accumulated in rows:
        amount = float(amount or 0.0)
        accumulated = float(accumulated)
        remaining = amount - accumulated
        if remaining <= 0.005:
            continue
        daily = min(remaining, amount / (int(life_months) * per_month))
        total += daily
        updates.append(
            (round(accumulated + daily, 2), round(amount - accumulated - daily, 2), capex_id)
        )
    if total <= 0.005:
        return
    total = round(total, 2)
    ctx.conn.executemany(
        "UPDATE finance.capex SET accumulated_depreciation = ?, net_book_value = ? "
        "WHERE capex_id = ?",
        updates,
    )
    ctx.ledger.post(
        "depreciation",
        [("7000", total), ("1590", -total)],
        memo="daily depreciation",
        ref_type="depreciation",
        ref_id=f"DEPRECIATION-{ctx.sim_date:%Y%m%d}",
        causation_type="schedule",
        causation_id=f"DEPRECIATION-{ctx.sim_date:%Y%m%d}",
        correlation_id=f"DEPRECIATION-{ctx.sim_date:%Y%m}",
    )


def _general_admin(ctx: DayContext) -> None:
    amount = round(ctx.params.finance.other_opex_daily, 2)
    if amount <= 0:
        return
    ctx.ledger.post(
        "general_admin",
        [("6600", amount), ("1000", -amount)],
        memo="general & administrative",
        ref_type="opex",
        ref_id=f"GNA-{ctx.sim_date:%Y%m%d}",
        cash_bucket="cash_out_opex",
        causation_type="schedule",
        causation_id=f"GNA-{ctx.sim_date:%Y%m%d}",
        correlation_id=f"GNA-{ctx.sim_date:%Y%m}",
    )


def _month_close(ctx: DayContext) -> None:
    """Roll the month's revenue and expense accounts into retained earnings."""
    ctx.ledger.flush(ctx.conn)
    month_start = ctx.sim_date.replace(day=1)
    rows = ctx.conn.execute(
        """
        SELECT account_code, sum(debit) - sum(credit) AS net
        FROM finance.gl_entries
        WHERE sim_date >= ? AND sim_date <= ? AND coalesce(ref_type, '') <> 'month_close'
          AND account_type IN ('revenue', 'contra_revenue', 'cogs', 'opex',
                               'contra_opex', 'depreciation', 'interest', 'other_income')
        GROUP BY account_code
        HAVING abs(sum(debit) - sum(credit)) > 0.004
        ORDER BY account_code
        """,
        [month_start, ctx.sim_date],
    ).fetchall()
    if not rows:
        return
    lines = [(code, -float(net)) for code, net in rows]
    lines.append(("3100", float(sum(net for _, net in rows))))
    ctx.ledger.post(
        "month_close",
        lines,
        memo=f"close {month_start:%Y-%m} to retained earnings",
        ref_type="month_close",
        ref_id=f"MONTH-CLOSE-{month_start:%Y%m}",
        causation_type="schedule",
        causation_id=f"MONTH-CLOSE-{month_start:%Y%m}",
        correlation_id=f"MONTH-CLOSE-{month_start:%Y%m}",
    )


def _account_balance(ctx: DayContext, code: str) -> float:
    """Credit balance of a liability account, including today's buffered lines."""
    row = ctx.conn.execute(
        "SELECT coalesce(sum(credit) - sum(debit), 0) FROM finance.gl_entries "
        "WHERE account_code = ? AND sim_date <= ?",
        [code, ctx.sim_date],
    ).fetchone()
    return float(row[0] or 0.0)


# ---------------------------------------------------------------- rollups


def _write_pnl(ctx: DayContext) -> None:
    rows = ctx.conn.execute(
        "SELECT account_code, sum(debit) - sum(credit) FROM finance.gl_entries "
        "WHERE sim_date = ? AND coalesce(ref_type, '') <> 'month_close' GROUP BY account_code",
        [ctx.sim_date],
    ).fetchall()

    buckets = {name: 0.0 for name in set(PNL_MAP.values())}
    for code, net in rows:
        column = PNL_MAP.get(code)
        if column is None:
            continue
        # Revenue and other income carry credit balances, so their net debit is
        # negative; expenses and contra-revenue carry debits and pass straight through.
        sign = -1.0 if code in CREDIT_BALANCE_CODES else 1.0
        buckets[column] += sign * float(net or 0.0)

    dtc_revenue = buckets.get("dtc_revenue", 0.0)
    wholesale_revenue = buckets.get("wholesale_revenue", 0.0)
    gross_revenue = dtc_revenue + wholesale_revenue
    discounts = buckets.get("discounts", 0.0)
    returns_allowance = buckets.get("returns_allowance", 0.0)
    net_revenue = gross_revenue - discounts - returns_allowance
    cogs = buckets.get("cogs", 0.0)
    gross_profit = net_revenue - cogs
    marketing = buckets.get("marketing_spend", 0.0)
    payroll = buckets.get("payroll", 0.0)
    warehouse = buckets.get("warehouse_cost", 0.0)
    freight = buckets.get("freight_cost", 0.0)
    chargebacks = buckets.get("chargebacks", 0.0)
    other_opex = buckets.get("other_opex", 0.0)
    ebitda = gross_profit - (marketing + payroll + warehouse + freight + chargebacks + other_opex)
    depreciation = buckets.get("depreciation", 0.0)
    interest = buckets.get("interest_expense", 0.0)
    other_income = buckets.get("other_income", 0.0)
    net_income = ebitda - depreciation - interest + other_income

    ctx.conn.execute("DELETE FROM finance.pnl_daily WHERE sim_date = ?", [ctx.sim_date])
    ctx.conn.execute(
        "INSERT INTO finance.pnl_daily "
        "(sim_date, dtc_revenue, wholesale_revenue, gross_revenue, "
        "discounts, returns_allowance, net_revenue, cogs, gross_profit, marketing_spend, payroll, "
        "warehouse_cost, freight_cost, chargebacks, other_opex, ebitda, depreciation, "
        "interest_expense, other_income, net_income) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ctx.sim_date,
            round(dtc_revenue, 2),
            round(wholesale_revenue, 2),
            round(gross_revenue, 2),
            round(discounts, 2),
            round(returns_allowance, 2),
            round(net_revenue, 2),
            round(cogs, 2),
            round(gross_profit, 2),
            round(marketing, 2),
            round(payroll, 2),
            round(warehouse, 2),
            round(freight, 2),
            round(chargebacks, 2),
            round(other_opex, 2),
            round(ebitda, 2),
            round(depreciation, 2),
            round(interest, 2),
            round(other_income, 2),
            round(net_income, 2),
        ],
    )
    ctx.metrics["net_revenue"] = round(net_revenue, 2)
    ctx.metrics["net_income"] = round(net_income, 2)


def _write_cash(ctx: DayContext) -> None:
    flow = ctx.ledger.cash_flow
    net_change = round(sum(flow.values()), 2)
    closing = round(ctx.opening_cash + net_change, 2)

    # Credit reporting follows the facilities that can actually be drawn today.
    # A matured line contributes no limit and no headroom, which is the whole
    # point: available_liquidity has to fall when a facility lapses.
    limit, drawn = revolver_capacity(ctx)

    ctx.conn.execute("DELETE FROM finance.cash_daily WHERE sim_date = ?", [ctx.sim_date])
    ctx.conn.execute(
        "INSERT INTO finance.cash_daily "
        "(sim_date, opening_cash, cash_in_dtc, cash_in_inventory_liquidation, "
        "cash_in_wholesale_ar, cash_in_financing, cash_in_windfall, cash_out_ap, "
        "cash_out_opex, cash_out_tax, cash_out_payroll, "
        "cash_out_marketing, cash_out_deposits, cash_out_debt_service, cash_out_capex, "
        "net_change, closing_cash, credit_line_limit, credit_line_drawn, available_liquidity) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ctx.sim_date,
            round(ctx.opening_cash, 2),
            round(flow["cash_in_dtc"], 2),
            round(flow["cash_in_inventory_liquidation"], 2),
            round(flow["cash_in_wholesale_ar"], 2),
            round(flow["cash_in_financing"], 2),
            round(flow["cash_in_windfall"], 2),
            round(flow["cash_out_ap"], 2),
            round(flow["cash_out_opex"], 2),
            round(flow["cash_out_tax"], 2),
            round(flow["cash_out_payroll"], 2),
            round(flow["cash_out_marketing"], 2),
            round(flow["cash_out_deposits"], 2),
            round(flow["cash_out_debt_service"], 2),
            round(flow["cash_out_capex"], 2),
            net_change,
            closing,
            round(limit, 2),
            round(drawn, 2),
            round(closing + max(0.0, limit - drawn), 2),
        ],
    )
    ctx.metrics["closing_cash"] = closing
    ctx.metrics["credit_line_limit"] = round(limit, 2)
    ctx.metrics["credit_line_drawn"] = round(drawn, 2)
