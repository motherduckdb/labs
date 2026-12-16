"""Ownership effects used by terminal-state scoring."""

from __future__ import annotations

import duckdb


def ownership_retained_pct(conn: duckdb.DuckDBPyConnection) -> float:
    """Cumulative founder ownership after proactive equity raises."""
    row = conn.execute(
        "SELECT ownership_retained_pct FROM finance.equity_events "
        "WHERE status = 'funded' "
        "ORDER BY sim_date DESC, equity_event_id DESC LIMIT 1"
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else 1.0


__all__ = ["ownership_retained_pct"]
