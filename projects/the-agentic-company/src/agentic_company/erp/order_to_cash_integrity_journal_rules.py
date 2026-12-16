"""Journal-reconciliation SQL for O2C integrity checks."""

from __future__ import annotations


def _journal_reconciliation_sql(*, scoped: bool = False) -> str:
    """Compare document links with the GL using one scan of each source.

    The previous long-form ``UNION ALL`` pivot scanned
    ``finance.o2c_journal_links`` once per account. Keeping the aggregate wide
    makes the work proportional to link rows, not to link rows multiplied by
    the number of supported accounts.
    """
    account_columns = (
        ("1000", "cash_delta"),
        ("1100", "ar_delta"),
        ("1200", "inventory_delta"),
        ("2150", "customer_advance_delta"),
        ("2200", "tax_payable_delta"),
        ("4000", "dtc_revenue_delta"),
        ("4100", "wholesale_revenue_delta"),
        ("4150", "shipping_revenue_delta"),
        ("4200", "discount_delta"),
        ("4300", "returns_delta"),
        ("5000", "cogs_delta"),
        ("6500", "fee_delta"),
        ("6400", "chargeback_delta"),
        ("6300", "freight_delta"),
    )
    journal_filter = (
        " AND journal_id IN (SELECT journal_id FROM scope_journals)" if scoped else ""
    )
    link_sums = ", ".join(
        f"sum({column}) AS link_{account}" for account, column in account_columns
    )
    gl_sums = ", ".join(
        f"sum(debit-credit) FILTER (WHERE account_code = '{account}') AS gl_{account}"
        for account, _column in account_columns
    )
    comparisons = " OR ".join(
        f"abs(coalesce(l.link_{account}, 0) - coalesce(g.gl_{account}, 0)) > 0.005"
        for account, _column in account_columns
    )
    supported = ",".join(repr(account) for account, _column in account_columns)
    return (
        "WITH links AS (SELECT journal_id, count(*) AS link_count, "
        + link_sums
        + " FROM finance.o2c_journal_links WHERE true"
        + journal_filter
        + " GROUP BY journal_id), gl AS (SELECT journal_id, count(*) AS gl_line_count, "
        + gl_sums
        + f", count(*) FILTER (WHERE account_code NOT IN ({supported})) "
        "AS unexpected_account_count "
        "FROM finance.gl_entries WHERE ref_type = 'order_to_cash_batch' "
        + journal_filter
        + " GROUP BY journal_id) "
        "SELECT coalesce(l.journal_id, g.journal_id) AS journal_id "
        "FROM links l FULL OUTER JOIN gl g USING (journal_id) WHERE "
        "coalesce(l.link_count, 0) = 0 OR coalesce(g.gl_line_count, 0) = 0 "
        "OR coalesce(g.unexpected_account_count, 0) > 0 OR "
        + comparisons
        + " LIMIT 1"
    )
