"""The sanity suite: loud, non-fatal checks that run at the end of every tick.

These are the invariants that, if they break, mean the dataset is lying — a
ledger that does not balance, negative inventory, cash that appeared from
nowhere. Failures are written to `sim.run_log` at WARN and echoed to stderr;
they never abort the run, because a half-written simulation is harder to debug
than a complete one with a warning attached.

Plausibility bands (conversion, return rate, fill rate, DSO) are deliberately
wide. They catch a generator that has gone structurally wrong, not a bad week.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import date, timedelta

import duckdb

from agentic_company.state import append_run_log

# Longest lag from shipment to return, matching the `returns.lag_days_*`
# defaults. Shipments newer than this have not finished returning, so they are
# excluded from both sides of the return-rate check.
RETURN_LAG_MAX_DAYS = 17
MIN_RETURN_SAMPLE_UNITS = 400


@dataclass
class Finding:
    check: str
    severity: str  # "error" | "warn"
    message: str
    detail: dict | None = None

    def __str__(self) -> str:
        return f"[{self.severity.upper()}] {self.check}: {self.message}"


def run_sanity_suite(
    conn: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    *,
    echo: bool = True,
) -> list[Finding]:
    findings: list[Finding] = []
    for check in (
        _check_ledger_balances,
        _check_inventory_non_negative,
        _check_cash_traceable,
        _check_accounting_integrity,
        _check_conversion_band,
        _check_return_rate_band,
        _check_fill_rate_band,
        _check_dso_band,
        _check_orphan_references,
        _check_rollup_coverage,
        _check_revenue_present,
    ):
        try:
            findings.extend(check(conn, start_date, end_date))
        except Exception as exc:  # a broken check must not kill the tick
            findings.append(
                Finding(check.__name__, "warn", f"check raised {type(exc).__name__}: {exc}")
            )

    for finding in findings:
        append_run_log(
            conn,
            end_date,
            "WARN" if finding.severity == "warn" else "ERROR",
            "sanity",
            f"{finding.check}: {finding.message}",
            finding.detail,
        )
        if echo:
            print(str(finding), file=sys.stderr)
    return findings


# ---------------------------------------------------------------- checks


def _check_ledger_balances(conn, start: date, end: date) -> list[Finding]:
    rows = conn.execute(
        "SELECT sim_date, round(sum(debit) - sum(credit), 2) AS diff FROM finance.gl_entries "
        "WHERE sim_date >= ? AND sim_date <= ? GROUP BY sim_date "
        "HAVING abs(sum(debit) - sum(credit)) > 0.005 ORDER BY sim_date",
        [start, end],
    ).fetchall()
    if not rows:
        return []
    return [
        Finding(
            "ledger_balances",
            "error",
            f"{len(rows)} day(s) where debits != credits, first {rows[0][0]} off by {rows[0][1]}",
            {"days": [str(r[0]) for r in rows[:10]]},
        )
    ]


def _check_inventory_non_negative(conn, start: date, end: date) -> list[Finding]:
    row = conn.execute(
        "SELECT count(*), min(on_hand_units) FROM ops.inventory_snapshots "
        "WHERE sim_date >= ? AND sim_date <= ? AND on_hand_units < 0",
        [start, end],
    ).fetchone()
    if not row or not row[0]:
        return []
    return [
        Finding(
            "inventory_non_negative",
            "error",
            f"{row[0]} snapshot row(s) with negative on-hand, worst {row[1]}",
        )
    ]


def _check_cash_traceable(conn, start: date, end: date) -> list[Finding]:
    findings = []
    drift = conn.execute(
        """
        SELECT sim_date, round(closing_cash - opening_cash - net_change, 2) AS drift
        FROM finance.cash_daily WHERE sim_date >= ? AND sim_date <= ?
          AND abs(closing_cash - opening_cash - net_change) > 0.02
        ORDER BY sim_date
        """,
        [start, end],
    ).fetchall()
    if drift:
        findings.append(
            Finding(
                "cash_traceable",
                "error",
                f"{len(drift)} day(s) where closing != opening + net_change, "
                f"first {drift[0][0]} off by {drift[0][1]}",
            )
        )

    # Every dollar of cash on the statement must also be a GL cash posting.
    mismatch = conn.execute(
        """
        WITH gl AS (
            SELECT sim_date, round(sum(debit) - sum(credit), 2) AS delta
            FROM finance.gl_entries WHERE account_code = '1000'
              AND sim_date >= ? AND sim_date <= ? GROUP BY sim_date
        )
        SELECT c.sim_date, c.net_change, coalesce(gl.delta, 0)
        FROM finance.cash_daily c LEFT JOIN gl ON gl.sim_date = c.sim_date
        WHERE c.sim_date >= ? AND c.sim_date <= ?
          AND abs(c.net_change - coalesce(gl.delta, 0)) > 0.02
        ORDER BY c.sim_date
        """,
        [start, end, start, end],
    ).fetchall()
    if mismatch:
        findings.append(
            Finding(
                "cash_traceable",
                "error",
                f"{len(mismatch)} day(s) where cash_daily.net_change != GL cash movement, "
                f"first {mismatch[0][0]}: {mismatch[0][1]} vs {mismatch[0][2]}",
            )
        )

    negative = conn.execute(
        "SELECT sim_date, closing_cash, credit_line_drawn FROM finance.cash_daily "
        "WHERE sim_date >= ? AND sim_date <= ? AND closing_cash < 0 ORDER BY sim_date",
        [start, end],
    ).fetchall()
    if negative:
        undrawn = [r for r in negative if float(r[2] or 0) <= 0]
        if undrawn:
            findings.append(
                Finding(
                    "cash_traceable",
                    "error",
                    f"cash went negative on {undrawn[0][0]} with nothing drawn on the credit line",
                )
            )
        else:
            findings.append(
                Finding(
                    "cash_traceable",
                    "warn",
                    f"{len(negative)} day(s) of negative cash, fully drawn on the revolver "
                    f"(first {negative[0][0]})",
                )
            )

    # cash_out_ap is the AP subledger's cash line: any day it diverges from
    # finance.ap_payments means a posting site is routing non-bill cash through
    # the AP bucket (or a bill payment skipped the subledger).
    ap_mismatch = conn.execute(
        """
        WITH pay AS (
            SELECT sim_date, round(sum(amount), 2) AS paid
            FROM finance.ap_payments
            WHERE sim_date >= ? AND sim_date <= ? GROUP BY sim_date
        )
        SELECT c.sim_date, coalesce(-c.cash_out_ap, 0), coalesce(pay.paid, 0)
        FROM finance.cash_daily c LEFT JOIN pay USING (sim_date)
        WHERE c.sim_date >= ? AND c.sim_date <= ?
          AND abs(coalesce(-c.cash_out_ap, 0) - coalesce(pay.paid, 0)) > 0.02
        ORDER BY c.sim_date
        """,
        [start, end, start, end],
    ).fetchall()
    if ap_mismatch:
        findings.append(
            Finding(
                "cash_traceable",
                "error",
                f"{len(ap_mismatch)} day(s) where cash_out_ap != ap_payments, "
                f"first {ap_mismatch[0][0]}: {ap_mismatch[0][1]} vs {ap_mismatch[0][2]}",
            )
        )
    return findings


def _check_accounting_integrity(conn, start: date, end: date) -> list[Finding]:
    """Catch semantically bad accounting that balanced journals cannot reveal."""
    findings = []

    unclosed = conn.execute(
        """
        WITH closed AS (
            SELECT DISTINCT date_trunc('month', sim_date)::DATE AS month_start
            FROM finance.gl_entries
            WHERE ref_type = 'month_close' AND sim_date <= ?
        )
        SELECT c.month_start, e.account_code,
               round(sum(e.debit) - sum(e.credit), 2) AS residual
        FROM closed c
        JOIN finance.gl_entries e
          ON date_trunc('month', e.sim_date)::DATE = c.month_start
        WHERE e.account_type IN (
            'revenue', 'contra_revenue', 'cogs', 'opex', 'contra_opex',
            'depreciation', 'interest', 'other_income'
        )
        GROUP BY c.month_start, e.account_code
        HAVING abs(sum(e.debit) - sum(e.credit)) > 0.02
        ORDER BY c.month_start, e.account_code
        """,
        [end],
    ).fetchall()
    if unclosed:
        findings.append(
            Finding(
                "accounting_integrity",
                "error",
                f"{len(unclosed)} temporary account balance(s) survived month close; "
                f"first {unclosed[0][0]} account {unclosed[0][1]} "
                f"residual {unclosed[0][2]}",
            )
        )

    gain = conn.execute(
        """
        SELECT count(DISTINCT ref_id), coalesce(sum(credit - debit), 0)
        FROM finance.gl_entries
        WHERE sim_date <= ? AND ref_type = 'inventory_disposition'
          AND account_code IN ('8000', '8100', '8200', '8300')
          AND credit > debit
        """,
        [end],
    ).fetchone()
    if gain and int(gain[0] or 0):
        findings.append(
            Finding(
                "accounting_integrity",
                "error",
                f"{gain[0]} inventory disposition(s) booked "
                f"${float(gain[1]):,.2f} of gains; ERP salvage policy forbids gains",
            )
        )

    bad_dispositions = conn.execute(
        """
        WITH journals AS (
            SELECT ref_id,
                   count(DISTINCT journal_id) AS journals,
                   count(DISTINCT memo) AS memos,
                   any_value(memo) AS memo,
                   coalesce(sum(debit - credit) FILTER (
                       WHERE account_code = '1000'
                   ), 0)::DOUBLE AS proceeds,
                   coalesce(sum(credit - debit) FILTER (
                       WHERE account_code = '1200'
                   ), 0)::DOUBLE
                       AS inventory_relief,
                   coalesce(sum(debit - credit) FILTER (
                       WHERE account_code = '5100'
                   ), 0)::DOUBLE AS write_down,
                   count(*) FILTER (
                       WHERE account_code NOT IN ('1000', '1200', '5100')
                   ) AS unexpected_lines
            FROM finance.gl_entries
            WHERE sim_date <= ? AND ref_type = 'inventory_disposition'
            GROUP BY ref_id
        ),
        events AS (
            SELECT document_id AS ref_id, count(*) AS events,
                   any_value(json_extract_string(detail, '$.sku')) AS sku,
                   any_value(try_cast(
                       json_extract_string(detail, '$.qty') AS BIGINT
                   )) AS qty,
                   any_value(try_cast(
                       json_extract_string(detail, '$.carrying_value') AS DOUBLE
                   )) AS carrying_value,
                   any_value(try_cast(
                       json_extract_string(detail, '$.proceeds') AS DOUBLE
                   )) AS proceeds,
                   any_value(try_cast(
                       json_extract_string(detail, '$.write_down') AS DOUBLE
                   )) AS write_down,
                   any_value(try_cast(
                       json_extract_string(detail, '$.gain') AS DOUBLE
                   )) AS gain,
                   any_value(json_extract_string(
                       detail, '$.pricing_source'
                   )) AS pricing_source
            FROM workflow.events
            WHERE sim_date <= ? AND workflow = 'procure_to_pay'
              AND event_type = 'inventory_liquidation'
              AND document_type = 'inventory_disposition'
              AND outcome = 'accepted'
            GROUP BY document_id
        )
        SELECT coalesce(j.ref_id, e.ref_id)
        FROM journals j FULL OUTER JOIN events e USING (ref_id)
        WHERE j.ref_id IS NULL OR e.ref_id IS NULL OR e.events <> 1
           OR j.journals <> 1 OR j.memos <> 1 OR j.unexpected_lines <> 0
           OR e.sku IS NULL OR e.qty IS NULL OR e.carrying_value IS NULL
           OR e.proceeds IS NULL OR e.write_down IS NULL OR e.gain IS NULL
           OR e.pricing_source <> 'erp_salvage_policy'
           OR position(e.sku IN j.memo) = 0
           OR position(cast(e.qty AS VARCHAR) || ' x' IN j.memo) = 0
           OR abs(j.inventory_relief - e.carrying_value) > 0.02
           OR abs(j.proceeds - e.proceeds) > 0.02
           OR abs(j.write_down - e.write_down) > 0.02
           OR abs(e.proceeds + e.write_down - e.carrying_value) > 0.02
           OR abs(e.gain) > 0.005
        ORDER BY coalesce(j.ref_id, e.ref_id)
        """,
        [end, end],
    ).fetchall()
    if bad_dispositions:
        findings.append(
            Finding(
                "accounting_integrity",
                "error",
                f"{len(bad_dispositions)} inventory disposition journal(s) lack a "
                f"one-to-one typed SKU/quantity/carrying-value label; first "
                f"{bad_dispositions[0][0]}",
            )
        )

    cash_mismatch = conn.execute(
        """
        WITH liquidation_gl AS (
            SELECT sim_date, sum(debit - credit)::DOUBLE AS amount
            FROM finance.gl_entries
            WHERE sim_date <= ? AND ref_type = 'inventory_disposition'
              AND account_code = '1000'
            GROUP BY sim_date
        )
        SELECT g.sim_date, g.amount,
               coalesce(c.cash_in_inventory_liquidation, 0)::DOUBLE
        FROM liquidation_gl g
        LEFT JOIN finance.cash_daily c USING (sim_date)
        WHERE abs(g.amount - coalesce(c.cash_in_inventory_liquidation, 0)) > 0.02
        ORDER BY g.sim_date
        """,
        [end],
    ).fetchall()
    if cash_mismatch:
        findings.append(
            Finding(
                "accounting_integrity",
                "error",
                f"{len(cash_mismatch)} day(s) classify inventory liquidation outside "
                f"its cash bucket; first {cash_mismatch[0][0]}: "
                f"{cash_mismatch[0][1]} vs {cash_mismatch[0][2]}",
            )
        )

    legacy_balance = conn.execute(
        "SELECT coalesce(sum(credit - debit), 0) FROM finance.gl_entries "
        "WHERE sim_date <= ? AND account_code = '2400'",
        [end],
    ).fetchone()[0]
    if abs(float(legacy_balance or 0)) > 0.02:
        findings.append(
            Finding(
                "accounting_integrity",
                "error",
                f"legacy revolver account 2400 carries ${float(legacy_balance):,.2f}; "
                "account 2510 is the canonical liability",
            )
        )

    stale_facilities = conn.execute(
        """
        SELECT facility_id, drawn_amount, outstanding_balance
        FROM finance.debt_facilities
        WHERE facility_type = 'revolver'
          AND abs(coalesce(drawn_amount, 0) - coalesce(outstanding_balance, 0)) > 0.02
        ORDER BY facility_id
        """
    ).fetchall()
    if stale_facilities:
        findings.append(
            Finding(
                "accounting_integrity",
                "error",
                f"{len(stale_facilities)} revolver(s) report lifetime draws instead of "
                f"current utilization; first {stale_facilities[0][0]}: "
                f"{stale_facilities[0][1]} vs {stale_facilities[0][2]}",
            )
        )
    return findings


def _check_conversion_band(conn, start: date, end: date) -> list[Finding]:
    row = conn.execute(
        "SELECT avg(conversion_rate), min(conversion_rate), max(conversion_rate) "
        "FROM finance.kpi_daily WHERE sim_date >= ? AND sim_date <= ? AND sessions > 0",
        [start, end],
    ).fetchone()
    if not row or row[0] is None:
        return [Finding("conversion_band", "warn", "no session data in the window")]
    avg = float(row[0])
    if 0.01 <= avg <= 0.05:
        return []
    return [
        Finding(
            "conversion_band",
            "warn",
            f"mean DTC conversion {avg:.2%} is outside the 1–5% plausibility band "
            f"(range {float(row[1]):.2%}–{float(row[2]):.2%})",
        )
    ]


def _check_return_rate_band(conn, start: date, end: date) -> list[Finding]:
    """Measure returns against the shipments that produced them.

    A unit comes back 9–17 days after it ships, so both sides of the ratio have
    to be the same cohort, and that cohort has to be old enough for its whole
    return window to have elapsed. Comparing returns-in-window against
    shipments-in-window instead reports a near-zero rate on any tick shorter
    than the return window, which is an artefact rather than a finding.
    """
    cohort_cutoff = end - timedelta(days=RETURN_LAG_MAX_DAYS)
    shipped = conn.execute(
        "SELECT coalesce(sum(i.qty), 0) FROM dtc.order_items i JOIN dtc.orders o "
        "ON o.order_id = i.order_id WHERE o.ship_date IS NOT NULL AND o.ship_date <= ?",
        [cohort_cutoff],
    ).fetchone()[0]
    returned = conn.execute(
        "SELECT coalesce(sum(r.qty), 0) FROM dtc.returns r JOIN dtc.orders o "
        "ON o.order_id = r.order_id WHERE o.ship_date IS NOT NULL AND o.ship_date <= ?",
        [cohort_cutoff],
    ).fetchone()[0]

    shipped, returned = float(shipped or 0), float(returned or 0)
    if shipped < MIN_RETURN_SAMPLE_UNITS:
        return []
    rate = returned / shipped
    if 0.05 <= rate <= 0.25:
        return []
    return [
        Finding(
            "return_rate_band",
            "warn",
            f"return rate {rate:.1%} is outside the 5–25% plausibility band",
            {"returned_units": returned, "shipped_cohort_units": shipped},
        )
    ]


def _check_fill_rate_band(conn, start: date, end: date) -> list[Finding]:
    row = conn.execute(
        "SELECT coalesce(sum(qty_shipped), 0), coalesce(sum(qty_ordered), 0) "
        "FROM wholesale.wholesale_orders WHERE order_date >= ? AND order_date <= ? "
        "AND status IN ('shipped', 'partial', 'cancelled')",
        [start, end],
    ).fetchone()
    shipped, ordered = float(row[0] or 0), float(row[1] or 0)
    if ordered <= 0:
        return []
    fill = shipped / ordered
    if fill >= 0.70:
        return []
    return [
        Finding(
            "fill_rate_band",
            "warn",
            f"wholesale fill rate {fill:.1%} is implausibly low (< 70%)",
            {"shipped": shipped, "ordered": ordered},
        )
    ]


def _check_dso_band(conn, start: date, end: date) -> list[Finding]:
    row = conn.execute(
        "SELECT avg(dso) FROM finance.kpi_daily WHERE sim_date >= ? AND sim_date <= ? AND dso > 0",
        [start, end],
    ).fetchone()
    if not row or row[0] is None:
        return []
    dso = float(row[0])
    if 15.0 <= dso <= 150.0:
        return []
    return [
        Finding("dso_band", "warn", f"mean DSO {dso:.0f} days is outside the 15–150 day band")
    ]


def _check_orphan_references(conn, start: date, end: date) -> list[Finding]:
    checks = [
        (
            "order_items -> orders",
            "SELECT count(*) FROM dtc.order_items i WHERE i.sim_date >= ? AND i.sim_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM dtc.orders o WHERE o.order_id = i.order_id)",
        ),
        (
            "order_items -> skus",
            "SELECT count(*) FROM dtc.order_items i WHERE i.sim_date >= ? AND i.sim_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM catalog.skus s WHERE s.sku = i.sku)",
        ),
        (
            "orders -> customers",
            "SELECT count(*) FROM dtc.orders o WHERE o.sim_date >= ? AND o.sim_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM dtc.customers c WHERE c.customer_id = o.customer_id)",
        ),
        (
            "returns -> order_items",
            "SELECT count(*) FROM dtc.returns r WHERE r.sim_date >= ? AND r.sim_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM dtc.order_items i "
            "                WHERE i.order_item_id = r.order_item_id)",
        ),
        (
            "wholesale_shipments -> wholesale_orders",
            "SELECT count(*) FROM wholesale.wholesale_shipments s "
            "WHERE s.sim_date >= ? AND s.sim_date <= ? AND NOT EXISTS "
            "(SELECT 1 FROM wholesale.wholesale_orders o "
            " WHERE o.wholesale_order_id = s.wholesale_order_id)",
        ),
        (
            "ar_invoices -> retail_accounts",
            "SELECT count(*) FROM finance.ar_invoices v WHERE v.sim_date >= ? AND v.sim_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM wholesale.retail_accounts a "
            "                WHERE a.account_id = v.account_id)",
        ),
        (
            "account_prospects -> resulting retail_accounts",
            "SELECT count(*) FROM wholesale.account_prospects p "
            "WHERE p.decided_date >= ? AND p.decided_date <= ? "
            "AND p.resulting_account_id IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM wholesale.retail_accounts a "
            " WHERE a.account_id = p.resulting_account_id)",
        ),
        (
            "po_receipts -> purchase_orders",
            "SELECT count(*) FROM ops.po_receipts r WHERE r.sim_date >= ? AND r.sim_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM ops.purchase_orders p WHERE p.po_id = r.po_id)",
        ),
        (
            "po_receipts -> inbound_containers",
            "SELECT count(*) FROM ops.po_receipts r WHERE r.sim_date >= ? AND r.sim_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM ops.inbound_containers c "
            "WHERE c.container_id = r.container_id)",
        ),
        (
            "inbound_containers -> purchase_orders",
            "SELECT count(*) FROM ops.inbound_containers c WHERE c.depart_date >= ? "
            "AND c.depart_date <= ? AND NOT EXISTS "
            "(SELECT 1 FROM ops.purchase_orders p WHERE p.po_id = c.po_id)",
        ),
        (
            "released po_requests -> purchase_orders",
            "SELECT count(*) FROM ops.po_requests r WHERE r.sim_date >= ? "
            "AND r.sim_date <= ? AND r.status = 'released' AND NOT EXISTS "
            "(SELECT 1 FROM ops.purchase_orders p WHERE p.po_id = r.po_id)",
        ),
        (
            "ap_payments -> ap_bills",
            "SELECT count(*) FROM finance.ap_payments p WHERE p.sim_date >= ? "
            "AND p.sim_date <= ? AND NOT EXISTS "
            "(SELECT 1 FROM finance.ap_bills b WHERE b.bill_id = p.bill_id)",
        ),
        (
            "order_allocations -> order_lines",
            "SELECT count(*) FROM ops.order_allocations a "
            "WHERE a.sim_date >= ? AND a.sim_date <= ? AND ("
            "(a.channel = 'dtc' AND NOT EXISTS ("
            "SELECT 1 FROM dtc.order_items i WHERE i.order_item_id = a.order_line_id "
            "AND i.order_id = a.order_id)) OR "
            "(a.channel = 'wholesale' AND NOT EXISTS ("
            "SELECT 1 FROM wholesale.wholesale_order_items i "
            "WHERE i.wholesale_order_item_id = a.order_line_id "
            "AND i.wholesale_order_id = a.order_id)) OR "
            "a.channel NOT IN ('dtc', 'wholesale'))",
        ),
        (
            "outbound_shipments -> allocations",
            "SELECT count(*) FROM ops.outbound_shipments s "
            "WHERE s.sim_date >= ? AND s.sim_date <= ? "
            "AND s.allocation_id IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM ops.order_allocations a "
            "WHERE a.allocation_id = s.allocation_id)",
        ),
        (
            "customer_receipts -> ar_invoices",
            "SELECT count(*) FROM finance.customer_receipts r "
            "WHERE r.sim_date >= ? AND r.sim_date <= ? "
            "AND r.invoice_id IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM finance.ar_invoices i WHERE i.invoice_id = r.invoice_id)",
        ),
    ]
    findings = []
    for label, sql in checks:
        count = conn.execute(sql, [start, end]).fetchone()[0]
        if count:
            findings.append(
                Finding("orphan_references", "error", f"{count} orphan row(s) in {label}")
            )
    return findings


def _check_rollup_coverage(conn, start: date, end: date) -> list[Finding]:
    expected = (end - start).days + 1
    findings = []
    for table in ("finance.pnl_daily", "finance.cash_daily", "finance.kpi_daily"):
        count = conn.execute(
            f"SELECT count(*) FROM {table} WHERE sim_date >= ? AND sim_date <= ?", [start, end]
        ).fetchone()[0]
        if count != expected:
            findings.append(
                Finding(
                    "rollup_coverage",
                    "error",
                    f"{table} has {count} rows for a {expected}-day window",
                )
            )
    return findings


def _check_revenue_present(conn, start: date, end: date) -> list[Finding]:
    row = conn.execute(
        "SELECT coalesce(sum(dtc_revenue), 0), coalesce(sum(wholesale_revenue), 0) "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date <= ?",
        [start, end],
    ).fetchone()
    findings = []
    if float(row[0] or 0) <= 0:
        findings.append(Finding("revenue_present", "error", "no DTC revenue in the window"))
    if float(row[1] or 0) <= 0:
        findings.append(
            Finding("revenue_present", "warn", "no wholesale revenue in the window")
        )
    return findings
