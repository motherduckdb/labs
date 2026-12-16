"""The daily KPI close: one row of measures per simulated day.

:mod:`engine.finance` posts consequences — cash moves, a bill is raised, interest
accrues — and each of those is an entry in the ledger. This is the other kind of
write: nothing here changes what happened, it only measures it. Every number in
`finance.kpi_daily` is derived from rows another generator already wrote, which is
why the close runs last and why it can be called on its own against a world that
was built by hand.

Almost everything is measured over a trailing 28-day window. Four weeks is long
enough that one quiet Sunday cannot move a rate and short enough that a
month-old regime is out of it, and it is the same window
:mod:`engine.demand_signal` uses, so a rate quoted here and a rate quoted in a
briefing are the same arithmetic over the same days.

Two conventions worth knowing before reading the numbers:

*Undefined is not zero.* A ratio whose denominator is missing writes NULL, and
one whose denominator is real writes the value even when that value is zero. Days
of inventory divides by trailing COGS, so no COGS is unmeasurable while an empty
shelf is a true zero; turns divide by inventory value, so the two swap. The
quarterly grade averages these columns, and averaging a fabricated zero is how a
company that ran dry came out looking like one that held the band.

*Burn is what the business consumes.* The fixed-burn basis is cost-only, so it
cannot move when revenue dies; the operating basis is collections less operating
disbursements, and deliberately excludes financing draws, liquidation proceeds,
and revolver principal, because all three move cash without saying anything about
the rate the business is consuming it. Interest is added back from its own ledger
entries, since it is real consumption sitting inside an excluded bucket.
"""

from __future__ import annotations

from datetime import date, timedelta

import duckdb

from agentic_company.engine.context import DayContext

# The window nearly every rate below is measured over.
TRAILING_WINDOW_DAYS = 28
# Mean lag from shipment to return, matching the `returns.lag_days_mean` default.
RETURN_LAG_DAYS = 13


def operating_cash_flow(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> float:
    """Return operating cash for the half-open window ``[start, end)``.

    Financing, windfalls, liquidation proceeds, and revolver principal do not
    describe the business's consumption rate. Interest remains an operating use
    of cash even though it posts inside the excluded debt-service bucket.
    """
    cash = conn.execute(
        "SELECT coalesce(sum("
        "  coalesce(cash_in_dtc, 0) "
        "  + coalesce(cash_in_wholesale_ar, 0) "
        "  + coalesce(cash_out_ap, 0) "
        "  + coalesce(cash_out_opex, 0) "
        "  + coalesce(cash_out_tax, 0) "
        "  + coalesce(cash_out_payroll, 0) "
        "  + coalesce(cash_out_marketing, 0) "
        "  + coalesce(cash_out_deposits, 0) "
        "  + coalesce(cash_out_capex, 0)"
        "), 0)::DOUBLE FROM finance.cash_daily "
        "WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    ).fetchone()
    interest = conn.execute(
        "SELECT coalesce(sum(coalesce(credit, 0) - coalesce(debit, 0)), 0)"
        "::DOUBLE FROM finance.gl_entries "
        "WHERE account_code = '1000' AND ref_type = 'interest' "
        "AND sim_date >= ? AND sim_date < ?",
        [start, end],
    ).fetchone()
    return float(cash[0] or 0.0) - float(interest[0] or 0.0)


def write_kpis(ctx: DayContext) -> None:
    start = ctx.sim_date - timedelta(days=TRAILING_WINDOW_DAYS)
    conn = ctx.conn

    trailing = conn.execute(
        """
        SELECT coalesce(sum(net_revenue), 0), coalesce(sum(cogs), 0),
               coalesce(sum(marketing_spend), 0),
               coalesce(sum(payroll + warehouse_cost + other_opex), 0),
               coalesce(sum(wholesale_revenue), 0),
               coalesce(sum(payroll), 0),
               coalesce(sum(warehouse_cost), 0),
               coalesce(sum(other_opex), 0),
               coalesce(sum(interest_expense), 0)
        FROM finance.pnl_daily WHERE sim_date > ? AND sim_date <= ?
        """,
        [start, ctx.sim_date],
    ).fetchone()
    trailing_net_revenue = float(trailing[0] or 0.0)
    trailing_cogs = float(trailing[1] or 0.0)
    trailing_opex = float(trailing[3] or 0.0)
    wholesale_trailing = trailing[4]
    one_time = conn.execute(
        """
        SELECT
          coalesce(sum(debit - credit) FILTER (
            WHERE account_code = '6100'
              AND ref_type = 'headcount_reduction'
          ), 0)::DOUBLE,
          coalesce(sum(debit - credit) FILTER (
            WHERE account_code = '6600'
              AND ref_type IN (
                'payables_terms_agreement',
                'supplier_qualification_sample',
                'debt_facility_funding'
              )
          ), 0)::DOUBLE
        FROM finance.gl_entries
        WHERE sim_date > ? AND sim_date <= ?
        """,
        [start, ctx.sim_date],
    ).fetchone()
    payroll_burn = max(
        0.0,
        float(trailing[5] or 0.0) - float(one_time[0] or 0.0),
    )
    warehouse_burn = float(trailing[6] or 0.0)
    other_opex_burn = max(
        0.0,
        float(trailing[7] or 0.0) - float(one_time[1] or 0.0),
    )
    interest_burn = float(trailing[8] or 0.0)
    fixed_burn_28d = (
        payroll_burn + warehouse_burn + other_opex_burn + interest_burn
    )
    fixed_burn_weekly = fixed_burn_28d / 4.0
    available_liquidity = conn.execute(
        "SELECT available_liquidity FROM finance.cash_daily WHERE sim_date = ?",
        [ctx.sim_date],
    ).fetchone()
    liquidity = float(available_liquidity[0] or 0.0) if available_liquidity else 0.0
    runway_weeks = (
        liquidity / fixed_burn_weekly
        if fixed_burn_weekly > 0
        else None
    )

    # Operating runway answers the question the fixed-burn runway cannot: how
    # long does the money last *at the rate this business is actually consuming
    # it*. `runway_weeks` divides liquidity by a cost-only basis, so it never
    # moves when the revenue engine dies — a company collecting nothing reads
    # exactly as comfortable as one collecting plan.
    #
    # Definition: collections minus operating disbursements over the trailing 28
    # days. Outflow buckets are stored negative, so the buckets simply add.
    #
    # Three buckets are deliberately absent, all for the same reason — they move
    # cash without telling you anything about the business's consumption rate.
    # Financing draws and inventory-liquidation proceeds would let a rescue or a
    # fire sale buy back reported runway. Debt service is excluded because
    # revolver principal is a wash against available liquidity: sweeping surplus
    # cash into a paydown converts cash into headroom and would otherwise read as
    # millions of burn. The interest inside that bucket is real consumption,
    # though, so it is added back below from its own ledger entries.
    operating_flow_28d = operating_cash_flow(
        conn, start + timedelta(days=1), ctx.sim_date + timedelta(days=1)
    )
    operating_burn_weekly = max(0.0, -operating_flow_28d) / 4.0
    operating_runway_weeks = (
        liquidity / operating_burn_weekly
        if operating_burn_weekly > 0
        else None
    )

    # Returns lag their shipment by roughly a fortnight, so the rate compares
    # this window's returns against the cohort that shipped a fortnight earlier.
    returned = conn.execute(
        "SELECT coalesce(sum(qty), 0) FROM dtc.returns "
        "WHERE sim_date > ? AND sim_date <= ?",
        [start, ctx.sim_date],
    ).fetchone()[0]
    units = conn.execute(
        "SELECT coalesce(sum(i.qty), 0) FROM dtc.order_items i JOIN dtc.orders o "
        "ON o.order_id = i.order_id WHERE o.ship_date > ? AND o.ship_date <= ?",
        [
            start - timedelta(days=RETURN_LAG_DAYS),
            ctx.sim_date - timedelta(days=RETURN_LAG_DAYS),
        ],
    ).fetchone()[0]
    # Fill rate is measured against *demand*, not against the subset of orders
    # the company managed to close out. Ordered units are the denominator, in the
    # same ordered-not-shipped sense as `engine.demand_signal`: a shipment that
    # never happened is the miss, so a warehouse that ships nothing into live
    # demand reads 0.0 rather than disappearing from the measure.
    #
    # An order still inside its promise window is not yet a miss, so it waits:
    # the window covers orders that reached a terminal state plus orders whose
    # requested ship date has passed. When no demand was due at all the rate is
    # undefined (None) — a dead company has not achieved a perfect fill.
    fill_shipped, fill_ordered = conn.execute(
        "SELECT coalesce(sum(least(coalesce(qty_shipped, 0), qty_ordered)), 0), "
        "coalesce(sum(qty_ordered), 0) "
        "FROM wholesale.wholesale_orders WHERE order_date > ? AND order_date <= ? "
        "AND (status IN ('shipped', 'partial', 'partially_shipped', 'cancelled') "
        "     OR coalesce(requested_ship_date, order_date) <= ?)",
        [start, ctx.sim_date, ctx.sim_date],
    ).fetchone()
    ar_balance = conn.execute(
        "SELECT coalesce(sum(amount - coalesce(amount_paid, 0) "
        "- coalesce(amount_credited, 0)), 0) FROM finance.ar_invoices "
        "WHERE status IN ('open', 'partially_paid') AND invoice_date <= ?",
        [ctx.sim_date],
    ).fetchone()[0]
    ap_balance = conn.execute(
        "SELECT coalesce(sum(amount - coalesce(amount_paid, 0)), 0) "
        "FROM finance.ap_bills "
        "WHERE coalesce(status, 'open') IN ('open', 'partially_paid') "
        "AND bill_date <= ?",
        [ctx.sim_date],
    ).fetchone()[0]
    csat = conn.execute(
        "SELECT avg(score) FROM cx.csat_responses "
        "WHERE sim_date > ? AND sim_date <= ?",
        [start, ctx.sim_date],
    ).fetchone()[0]
    ltv = conn.execute(
        "SELECT coalesce(avg(lifetime_revenue), 0) FROM dtc.customers "
        "WHERE lifetime_orders > 0"
    ).fetchone()[0]

    orders = int(ctx.get_metric("dtc_orders"))
    sessions = int(ctx.get_metric("sessions"))
    dtc_bookings_revenue = ctx.get_metric("dtc_bookings_revenue")
    new_customers = ctx.get_metric("new_customers")
    inventory_value = ctx.get_metric("inventory_value")

    daily_cogs = trailing_cogs / TRAILING_WINDOW_DAYS if trailing_cogs else 0.0
    daily_wholesale = float(wholesale_trailing or 0.0) / TRAILING_WINDOW_DAYS
    daily_spend = (trailing_cogs + trailing_opex) / TRAILING_WINDOW_DAYS

    conn.execute("DELETE FROM finance.kpi_daily WHERE sim_date = ?", [ctx.sim_date])
    conn.execute(
        "INSERT INTO finance.kpi_daily "
        "(sim_date, orders, aov, sessions, conversion_rate, "
        "return_rate, cac, ltv, fill_rate, dso, dpo, dio, inventory_turns, stockout_sku_count, "
        "csat_avg, headcount_total, run_rate_revenue, runway_weeks, "
        "fixed_burn_28d, fixed_burn_weekly, payroll_burn_weekly, "
        "warehouse_burn_weekly, other_opex_burn_weekly, interest_burn_weekly, "
        "operating_burn_weekly, operating_runway_weeks) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "?, ?, ?, ?, ?)",
        [
            ctx.sim_date,
            orders,
            round(dtc_bookings_revenue / orders, 2) if orders else 0.0,
            sessions,
            round(orders / sessions, 5) if sessions else 0.0,
            round(float(returned) / float(units), 5) if units else 0.0,
            round(ctx.get_metric("marketing_spend") / new_customers, 2) if new_customers else 0.0,
            round(float(ltv or 0.0), 2),
            round(float(fill_shipped or 0) / float(fill_ordered), 4)
            if fill_ordered
            else None,
            round(float(ar_balance or 0.0) / daily_wholesale, 1) if daily_wholesale > 0 else 0.0,
            round(float(ap_balance or 0.0) / daily_spend, 1) if daily_spend > 0 else 0.0,
            # NULL, not zero, when there is no trailing COGS to divide by: an
            # empty shelf really is zero days of cover and the quarterly grade
            # counts it, so "we could not compute this" needs its own value or
            # the two are indistinguishable.
            round(inventory_value / daily_cogs, 1) if daily_cogs > 0 else None,
            # Same split for turns: zero turns is real (stock sitting, nothing
            # sold), while an empty shelf makes the ratio undefined, not zero.
            round(daily_cogs * 365 / inventory_value, 2) if inventory_value > 0 else None,
            int(ctx.get_metric("stockout_sku_count")),
            round(float(csat), 3) if csat is not None else None,
            int(ctx.get_metric("headcount_total")),
            round(trailing_net_revenue * 365 / TRAILING_WINDOW_DAYS, 2),
            round(runway_weeks, 2) if runway_weeks is not None else None,
            round(fixed_burn_28d, 2),
            round(fixed_burn_weekly, 2),
            round(payroll_burn / 4.0, 2),
            round(warehouse_burn / 4.0, 2),
            round(other_opex_burn / 4.0, 2),
            round(interest_burn / 4.0, 2),
            round(operating_burn_weekly, 2),
            round(operating_runway_weeks, 2)
            if operating_runway_weeks is not None
            else None,
        ],
    )


__all__ = ["RETURN_LAG_DAYS", "TRAILING_WINDOW_DAYS", "write_kpis"]
