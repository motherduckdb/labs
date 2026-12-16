"""P2P-owned mutations for negotiated supplier payment terms."""

from __future__ import annotations

import duckdb


def extend_bill_due_dates(
    conn: duckdb.DuckDBPyConnection,
    bill_ids: list[str],
    extra_days: int,
) -> None:
    """Apply one accepted extension to exact open AP documents."""
    if extra_days <= 0 or not bill_ids:
        return
    conn.executemany(
        "UPDATE finance.ap_bills SET due_date = due_date + ? "
        "WHERE bill_id = ?",
        [(extra_days, bill_id) for bill_id in bill_ids],
    )


__all__ = ["extend_bill_due_dates"]
